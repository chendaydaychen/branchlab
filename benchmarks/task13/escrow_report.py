"""Check the two stage 23 matrices before aggregating."""
import csv
import json
from pathlib import Path
from statistics import median
import sys


def check(root, name, cases, modes):
    rows = list(map(json.loads,(root/(name+".jsonl")).read_text().splitlines()))
    expected = {(c,m,t) for c in cases for m in modes for t in range(3)}
    for r in rows:
        c,m,t = r["case"],r["mode"],r["trial"]
        expected.remove((c,m,t))
        if not r["oracle_pass"] or r["delay"]!=3000:
            raise ValueError(r)
        if name=="dyn":
            jobs = r["jobs"]
            if (len(jobs)!=4 or sum(j["package"] for j in jobs)!=(1 if c.endswith("skew") else 2)
                    or r["accepted"]!=(3 if c.endswith("skew") else 4)
                    or sum(j["calls"] for j in jobs)!=r["calls"]):
                raise ValueError(c)
        elif r["server"]+r["carrier"]!=cases[c]:
            raise ValueError(c)
    if expected:
        raise ValueError(expected)
    for c in cases:
        for m in modes:
            group = sorted((r for r in rows if r["case"]==c and r["mode"]==m),key=lambda r:r["trial"])
            times = [round(r["seconds"],4) for r in group]
            wait = (round(median(max(j["wait_ms"] for j in r["jobs"]) for r in group),2)
                    if name=="dyn" and m!="auto" else "")
            yield [c,m,*times,median(times),median(r["calls"] for r in group),wait]


if __name__=="__main__":
    root = Path(sys.argv[1])
    procurement = dict(unchanged="AX",irrelevant="AX",budget="AX",overweight="AY",
                       **{"carrier-valid":"BX","carrier-invalid":"BY"})
    rows = list(check(root,"proc",procurement,["T-OCC","StockOCC","BL-Semantic"]))
    rows += list(check(root,"dyn",["airline-even","airline-skew","warehouse-even","warehouse-skew"],
                       ["early","late","auto"]))
    with (root/"summary.csv").open("x",newline="") as out:
        writer = csv.writer(out,lineterminator="\n")
        writer.writerow("case mode t0_s t1_s t2_s median_s calls max_reservation_wait_ms".split())
        writer.writerows(rows)
