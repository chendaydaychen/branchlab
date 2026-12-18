"""Audit stage 21 matrices and export compact tables."""
import csv
import json
import math
from pathlib import Path
from statistics import median
import sys
from .wallet_summary import summarize, MODES
from .wallet_sweep import points
from .mechanism_benchmark import UNIFIED_CASES, UNIFIED_MODES


def save(name, header, rows):
    with (root / (name+".csv")).open("w", newline="") as out:
        writer = csv.writer(out,lineterminator="\n")
        writer.writerow(header.split())
        writer.writerows(rows)


def load(name):
    return list(map(json.loads,(root/(name+".jsonl")).read_text().splitlines()))


def grid(rows, keys, configs):
    remaining = {(key,t) for key in configs for t in range(3)}
    for r in rows:
        key = tuple(r[k] for k in keys.split())
        remaining.remove((key,r["trial"]))
        if not r["oracle_pass"]:
            raise ValueError(key)
    if remaining:
        raise ValueError(remaining)
    for key in configs:
        yield key, sorted([r for r in rows if tuple(r[k] for k in keys.split())==key],
                          key=lambda r:r["trial"])


def check():
    save("main","case mode t0_s t1_s t2_s median_s calls restarts repairs",
         list(summarize(root/"main.jsonl",3000,MODES+("BL-Auto",))))
    ab = sum([load("a-"+case) for case,_,_ in UNIFIED_CASES],[])
    table = []
    for key, group in grid(ab,"case strategy",[(c,m) for c,_,_ in UNIFIED_CASES for m in UNIFIED_MODES]):
        if any(r["outcome"]!="COMMITTED" or r["config"]["model_delay"]!=3000 for r in group):
            raise ValueError(key)
        times = [round(r["logical_total_ms"]/1000,4) for r in group]
        table.append([*key,*times,median(times),median(r["model_calls"] for r in group)])
    save("ablation","case mode t0_s t1_s t2_s median_s calls",table)
    table = []
    for key, group in grid(load("sweep"),"n k delay mode",
                           [(*p,m) for p in points() for m in ("T-OCC","BL-Auto")]):
        times = [round(r["span_s"],4) for r in group]
        if any(len(r["jobs"])!=key[0] for r in group):
            raise ValueError(key)
        table.append([*key,*times,median(times),*[median(sum(j[f] for j in r["jobs"]) for r in group)
                     for f in ("model_calls","whole_restarts")]])
    save("sweep","agents invalid delay_ms mode t0_s t1_s t2_s median_s calls restarts",table)
    table = []
    for (mode,), group in grid(load("stream"),"mode",[(m,) for m in ("T-2PL","T-OCC","BL-Auto")]):
        for r in group:
            jobs = [j for j in r["jobs"] if 4<=j["end"]<4+r["seconds"]]
            ok = [j for j in jobs if j["outcome"]=="COMMITTED"]
            elapsed = sorted(j["end"]-j["start"] for j in ok)
            table.append([mode,r["trial"],len(jobs),len(ok),len(jobs)-len(ok),round(len(ok)/r["seconds"],4),
                          round(elapsed[math.ceil(.95*len(ok))-1],4)])
    save("stream","mode trial completed commits failed tps p95_commit_s",table)
    table = []
    for t in range(1,4):
        r=json.loads((root/f"live{t}/mixed-BL-Auto.json").read_text())
        if not r["oracle_pass"] or len(r["accepted"])!=3 or len(r["jobs"])!=4 or r["delay"]!=0:
            raise ValueError(t)
        table.append([t,round(r["span_s"],4),*[sum(j[f] for j in r["jobs"])
                      for f in ("model_calls","whole_restarts","local_repairs")]])
    save("live","trial seconds calls restarts repairs",table)


if __name__=="__main__":
    root=Path(sys.argv[1])
    check()
