"""Explain elapsed time on the last-finishing request of each wallet batch."""
import argparse
import csv
import json
from pathlib import Path

from .wallet_summary import EXTENDED, summarize


def profile(row):
    j = max(row["jobs"], key=lambda job: job["end_ns"])
    calls = [call for phase in j["phases"] for group in phase["repair_api"] for call in group]
    span = row["span_s"] * 1000
    model = j["model_wait_ms"]
    initial = j["initial_execution_ms"] - sum(p["initial_callback_ms"] or 0 for p in j["phases"])
    plan = j["initial_plan_ms"] or 0
    repair = sum(c["ms"] for c in calls)
    if row["mode"] == "BL-Batch" and any(c["operation"] == "get_candidate_context" for c in calls):
        raise ValueError("unexpected context export")
    values = dict(span=span, model=model, nonmodel=span-model, initial_nonmodel=initial,
                  plan=plan, repair_api=repair, remaining=span-model-initial-plan-repair,
                  validation=j["validation_ms"] or 0, lock_wait=j["lock_wait_ms"] or 0)
    return dict(case=row["case"], mode=row["mode"], trial=row["trial"], api_calls=len(calls),
                **{k+"_ms": round(v, 3) for k, v in values.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    list(summarize(args.raw, 3000, EXTENDED))
    data = [profile(row) for row in map(json.loads, args.raw.read_text().splitlines())
            if row["mode"] in ("BL-Set", "BL-Batch", "BL-Chain", "T-Predicate")]
    with args.out.open("x", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=data[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(data, key=lambda r: (r["case"], r["mode"], r["trial"])))
