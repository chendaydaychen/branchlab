"""Validate the full 20B matrix and report per-batch medians."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median

from .wallet_baselines import EXTENDED, MODES, wallet


def summarize(path, delay, modes=MODES):
    cases = {"split": 3, "mixed": 4}
    pending = {(c, m, t) for c in cases for m in modes for t in range(3)}
    results = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        case, mode, trial = key = r["case"], r["mode"], r["trial"]
        pending.remove(key)
        jobs = r["jobs"]
        n = cases[case]
        accepted = [i for i in r["order"] if jobs[i]["confirmation"]["supply"]]
        span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
        if (len(jobs) != n or sorted(r["order"]) != list(range(n))
                or r["delay"] != delay or r["revision"] != wallet.REVISION
                or not r["oracle_pass"] or r["accepted"] != accepted or len(accepted) != 3
                or (n == 4 and not {2, 3}.issubset(accepted))
                or span != r["span_s"] or span < 2*delay/1000
                or any(j["outcome"] != "COMMITTED" for j in jobs)):
            raise ValueError(key)
        if mode.startswith(("Calvin", "Aria")):
            priority = [(trial+j) % n for j in range(n)]
            if r["priority"] != priority or ("full" in mode and priority != r["order"]):
                raise ValueError(key)
            if n == 4 and next(i for i in priority if i < 2) not in accepted:
                raise ValueError(key)
        results[key] = (span, *(sum(j[k] for j in jobs)
                                for k in ("model_calls", "whole_restarts", "local_repairs")))
    if pending:
        raise ValueError(pending)
    for case in cases:
        for mode in modes:
            times, *counts = zip(*(results[case, mode, t] for t in range(3)))
            yield [case, mode, *(round(x, 4) for x in (*times, median(times))),
                   *map(median, counts)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--batch", action="store_true")
    args = parser.parse_args()
    rows = list(summarize(args.raw, args.delay, EXTENDED if args.batch else MODES))
    with args.out.open("x", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow("case mode trial0_s trial1_s trial2_s median_s calls restarts repairs".split())
        writer.writerows(rows)
