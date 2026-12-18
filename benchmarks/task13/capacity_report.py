"""Check the capacity matrix and join it with the original stage 21 CSV."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median
from .capacity_matrix import STRATEGIES


def verify(path, smoke=False):
    runs = 1 if smoke else 3
    delay = 50 if smoke else 3000
    inputs = {"airline": ([2],25500,{"1":1,"2":1},[1,1,0,0]),
              "warehouse": ([2,2],17000,{"1":4,"2":2,"3":1,"4":4,"5":3},[1,1,2,2])}
    missing = {(d,m,t) for d in inputs for m in STRATEGIES for t in range(runs)}
    stats = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        d,m,t = key = r["domain"],r["mode"],r["trial"]
        missing.remove(key)
        caps,amount,demand,expected = inputs[d]
        jobs = r["jobs"]
        order = sorted(range(4),key=lambda i:jobs[i]["commit_timestamp"])
        span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
        if (len(jobs)!=4 or not r["oracle_pass"] or r["delay"]!=delay or
                (r["capacities"],r["amount"],r["demand"])!=(caps,amount,demand)
                or order!=r["order"] or [jobs[i]["supply"] for i in order]!=expected
                or len({j["commit_timestamp"] for j in jobs})!=4 or span!=r["span_s"]
                or any(j["outcome"]!="COMMITTED" or j["cents"]!=amount*bool(j["supply"])
                       or j["model_calls"]<2 for j in jobs)):
            raise ValueError(key)
        if m.startswith(("Calvin-", "Aria-")) and order!=[(i+t)%4 for i in range(4)]:
            raise ValueError(("priority",key))
        stats[key] = (span,*(sum(j[f] for j in jobs)
                             for f in ("model_calls","whole_restarts","local_repairs")))
    if missing:
        raise ValueError(missing)
    for d in inputs:
        for m in STRATEGIES:
            times,*counts = zip(*(stats[d,m,t] for t in range(runs)))
            yield [d,m,*(round(x,4) for x in (*times,median(times))),*map(median,counts)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw",type=Path)
    parser.add_argument("wallet",type=Path)
    parser.add_argument("out",type=Path)
    args = parser.parse_args()
    with args.wallet.open() as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = list(reader)
    if (header != "case mode t0_s t1_s t2_s median_s calls restarts repairs".split()
            or len(rows)!=2*len(STRATEGIES)
            or {(r[0],r[1]) for r in rows}!={(d,m) for d in ("split","mixed") for m in STRATEGIES}):
        raise ValueError("unexpected payment matrix")
    table = [["21",*r] for r in rows]+[["22",*r] for r in verify(args.raw)]
    with args.out.open("x",newline="") as out:
        writer = csv.writer(out,lineterminator="\n")
        writer.writerow(["stage",*header])
        writer.writerows(table)


if __name__=="__main__":
    main()
