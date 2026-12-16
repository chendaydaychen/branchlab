"""Recheck the complete wallet matrix and report batch medians."""
import csv
import json
from pathlib import Path
from statistics import median
import sys


def summarize(root):
    modes = ("T-2PL", "T-OCC", "T-SSI", "T-Repair", "BL-Set")
    for case, n in (("split", 3), ("mixed", 4)):
        results = {m: [] for m in modes}
        for trial in range(3):
            path = root / f"{case}-{trial}.jsonl"
            missing = set(modes)
            for line in path.read_text().splitlines():
                r = json.loads(line)
                missing.remove(r["mode"])
                jobs = r["jobs"]
                order = r["order"]
                expected = [i for i in order if n == 3 or i >= 2 or i == next(x for x in order if x < 2)]
                if (r["case"] != case or r["trial"] != trial or r["delay"] != 3000 or not r["oracle_pass"]
                        or len(jobs) != n or sorted(order) != list(range(n)) or r["accepted"] != expected
                        or r["revision"] != "59a200c6d575d595120f1cb70fea53cef0632f6b"):
                    raise ValueError(path)
                for i, j in enumerate(jobs):
                    if (j["outcome"] != "COMMITTED" or j["confirmation"]["supply"] != int(i in expected)
                            or j["logical_total_ms"] < 3000*j["model_calls"] or j["model_calls"] < 2):
                        raise ValueError((path, i))
                span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
                if span != r["span_s"]:
                    raise ValueError(path)
                results[r["mode"]].append([span, *(sum(j[k] for j in jobs)
                    for k in ("model_calls", "whole_restarts", "local_repairs"))])
            if missing:
                raise ValueError((path, missing))
        for mode, samples in results.items():
            times = [round(row[0], 4) for row in samples]
            yield [case, mode, *times, median(times), *[median(v) for v in list(zip(*samples))[1:]]]


if __name__ == "__main__":
    rows = list(summarize(Path(sys.argv[1])))
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow("case mode trial0_s trial1_s trial2_s median_s calls restarts repairs".split())
    writer.writerows(rows)
