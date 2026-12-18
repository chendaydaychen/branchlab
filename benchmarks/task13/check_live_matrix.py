"""Verify a complete live procurement matrix before emitting a reviewable CSV."""
import csv
import json
import math
from pathlib import Path
import sys


EXPECTED = {"unchanged": "AX", "irrelevant": "AX", "budget": "AX", "overweight": "AY",
            "carrier-valid": "BX", "carrier-invalid": "BY"}
MODES = ("T-OCC", "T-2PL", "T-Repair", "BL-Semantic")


def verify(path):
    records = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        key = case, engine = r["case"], r["engine"]
        if key in records or case not in EXPECTED or engine not in MODES:
            raise ValueError(key)
        updated = case != "unchanged"
        locked = updated and engine == "T-2PL"
        order = "AX" if locked else EXPECTED[case]
        events = [event for event, _, _ in r["calls"]]
        if (not r["oracle_pass"] or r["outcome"] != "COMMITTED"
                or r["actual_business_rows"] != [[1001, *order]]
                or r["writer_outcome"] != (["COMMITTED"] if updated else [])
                or r.get("blocked", False) != locked
                or r["writer_commit_order"] != (("agent_first" if locked else "writer_first") if updated else None)
                or events[:2] != ["L1", "L2"] or r["model_calls"] != len(events)
                or not all(ok and math.isfinite(ms) and ms > 0 for _, ms, ok in r["calls"])
                or r["logical_total_ms"] + .1 < sum(ms for _, ms, _ in r["calls"])):
            raise ValueError(key)
        if engine == "BL-Semantic" and [e["event"] for e in r["evidence"]] != events:
            raise ValueError("missing model evidence")
        records[key] = [case, engine, order, round(r["logical_total_ms"]/1000, 3), len(events),
                        " ".join(events), r["whole_restarts"], r["local_repairs"],
                        round(r["writer_latency_ms"], 3) if updated else None,
                        round(r["writer_lock_ms"], 3) if updated else None,
                        sum(e["accepted"] for e in r["evidence"]) if engine == "BL-Semantic" else None]
    return [records[case, engine] for case in EXPECTED for engine in MODES]


if __name__ == "__main__":
    rows = verify(Path(sys.argv[1]))
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow("case engine order seconds calls events restarts repairs writer_ms writer_lock_ms accepted".split())
    out.writerows(rows)
