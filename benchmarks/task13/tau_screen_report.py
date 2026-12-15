"""Verify the paired retail and airline screen before aggregating any latencies."""
import argparse
import json
from pathlib import Path
from statistics import median

from .tau_retail import REVISION


def summarize(root):
    results = []
    for domain, tasks, changes, native in (
        ("retail", (0, 1), ("none", "stock", "price"), "focused"),
        ("airline", (0, 32), ("none", "enough", "shortage"), "BL-Semantic"),
    ):
        modes = ("T-OCC", "T-2PL", "T-SSI", "T-Cache", native)
        expected = {(i, c, m) for i in tasks for c in changes for m in modes}
        with (root / (domain + ".jsonl")).open() as source:
            for j in map(json.loads, source):
                mode, change = j["strategy"], j["change"]
                key = (j["task_index"], change, mode)
                expected.remove(key)
                if (j["revision"] != REVISION or not j["oracle_pass"] or not j["acknowledged_by_deadline"]
                        or j["outcome"] != "COMMITTED" or j["config"]["model_delay"] != 3000
                        or (j["writer_ms"] is None) != (change == "none")
                        or j["writer_first"] != (change != "none" and mode != "T-2PL")):
                    raise ValueError(f"invalid audit or schedule {key}")
                if domain == "airline" and j["accepted"] != (change != "shortage" or mode == "T-2PL"):
                    raise ValueError(f"incorrect booking outcome {key}")
                if mode == "T-SSI" and any(t.get("isolation") != "serializable" for t in j["trace"]):
                    raise ValueError(f"unexpected isolation {key}")
                results.append(dict(domain=domain, task=key[0], change=change, mode=mode,
                                    latency_ms=j["logical_total_ms"], calls=j["model_calls"],
                                    accepted=j.get("accepted"), writer_ms=j["writer_ms"],
                                    cache_hits=sum(len(t.get("cache_hits", [])) for t in j["trace"]),
                                    restarts=j["whole_restarts"],
                                    serialization_errors=sum(t.get("sqlstate") == "40001" for t in j["trace"])))
        if expected:
            raise ValueError(f"incomplete matrix {expected}")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    rows = summarize(args.archive)
    (args.archive / "summary.json").write_text(json.dumps(rows, indent=2) + "\n")
    for domain, task, change in sorted({(r["domain"], r["task"], r["change"]) for r in rows}):
        group = [r for r in rows if (r["domain"], r["task"], r["change"]) == (domain, task, change)]
        print(domain, task, change, [(r["mode"], round(r["latency_ms"]/1000, 2), r["calls"]) for r in group])
    for mode in sorted({r["mode"] for r in rows}):
        group = [r for r in rows if r["mode"] == mode and r["writer_ms"] is not None]
        print(mode, "writer median ms", round(median(r["writer_ms"] for r in group), 2),
              "serialization failures", sum(r["serialization_errors"] for r in group),
              "hits", sum(r["cache_hits"] for r in group))
