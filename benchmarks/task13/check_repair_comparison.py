"""Verify the small 17A-C matrix and print only aggregate measurements."""
import argparse
import json
import math
from itertools import product
from pathlib import Path


def check(ok, context):
    if not ok:
        raise ValueError(f"invalid sample: {context}")


def verify(root):
    expected = set(product(("airline", "warehouse"), ("T-Repair", "BL-Set")))
    for s in json.loads((root / "main/summary.json").read_text()):
        domain, mode = s["domain"], s["mode"]
        expected.remove((domain, mode))
        batch = json.loads((root / f"main/{domain}-4-partial-{mode}.json").read_text())
        rows = batch["rows"]
        check(batch["mode"] == mode and batch["domain"] == domain and batch["oracle_pass"]
              and batch["delay"] == 3000 and len(rows) == 4 and s["level"] == "partial"
              and all(r["outcome"] == "COMMITTED" for r in rows), (domain, mode))
        check((s["primary"], s["alternative"], s["rejected"]) ==
              ((2, 0, 2) if domain == "airline" else (2, 2, 0)), domain)
        for field, raw in (("calls", "model_calls"), ("repairs", "local_repairs"),
                           ("restarts", "whole_restarts")):
            check(s[field] == sum(r[raw] for r in rows), field)
        check(math.isfinite(s["span_s"]) and s["span_s"] >= 3 * max(r["model_calls"] for r in rows), domain)
        print(domain, mode, round(s["span_s"], 4), s["calls"], s["repairs"])
    check(not expected, expected)

    expected = set(product((0, 1), ("stock", "price"), ("T-Repair", "focused")))
    for line in (root / "retail.jsonl").read_text().splitlines():
        r = json.loads(line)
        key = r["task_index"], r["change"], r["strategy"]
        expected.remove(key)
        check(r["oracle_pass"] and r["writer_first"] and r["outcome"] == "COMMITTED"
              and r["config"]["model_delay"] == 3000 and math.isfinite(r["logical_total_ms"])
              and r["logical_total_ms"] >= 3000 * r["model_calls"] > 0, key)
        print(*key, round(r["logical_total_ms"] / 1000, 4), r["model_calls"], r["local_repairs"])
    check(not expected, expected)

    expected = set(product(("stable", "crossing"), ("T-Repair", "BL-Semantic")))
    for line in (root / "appworld.jsonl").read_text().splitlines():
        r = json.loads(line)
        key = r["change"], r["mode"]
        expected.remove(key)
        check(r["task"] == "07b42fd_1" and r["sql_pass"] and r["delay"] == 3000
              and math.isfinite(r["ms"]) and r["ms"] >= 3000 * r["calls"] > 0
              and r["official_pass"] is (True if r["change"] == "stable" else None), key)
        print(*key, round(r["ms"] / 1000, 4), r["calls"], r["repairs"])
    check(not expected, expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    verify(parser.parse_args().root)
