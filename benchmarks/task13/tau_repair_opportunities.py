"""Replay measured task-local selection inputs to count exact repeat opportunities."""
import argparse
from collections import Counter
import json
from pathlib import Path


def analyze(path):
    with path.open() as source:
        batches = [b for b in map(json.loads, source) if b["mode"] == "focused"
                   and b["interval"] == 10000 and b["trial"] == 0]
    if len(batches) != 1:
        raise ValueError("expected one comparable measured batch")
    batch, = batches
    start = batch["epoch_ns"] + batch["warmup"] * 10**9
    stop = start + batch["measured_seconds"] * 10**9
    outcomes, calls, repeats, affected = Counter(), Counter(), Counter(), Counter()
    for row in batch["rows"]:
        if not start <= row["arrival_ns"] < stop:
            continue
        if not row["oracle_pass"]:
            raise ValueError("failed business audit")
        status = row["outcome"]
        outcomes[status] += 1
        seen = {}
        hit = False
        for trace in row["trace"]:
            for c in trace["calls"]:
                if c["kind"] != "model" or not c["ok"]:
                    continue
                event = c["event"]
                calls[event] += 1
                # Exchange.decide uses the task's fixed preference and ordered input values.
                # Exclude quotes with user confirmation from selection reuse.
                if event == "proposal":
                    continue
                values = [i["value"] for i in c["context"]["inputs"]]
                key = event, json.dumps(values, sort_keys=True)
                if key in seen:
                    if seen[key] != c["output"]:
                        raise ValueError("equal selection inputs yielded different outputs")
                    repeats[event] += 1
                    hit = True
                seen[key] = c["output"]
        if hit:
            affected[status] += 1
    if sum(outcomes.values()) != 30:
        raise ValueError("incomplete arrival window")
    return dict(outcomes=outcomes, calls=calls, repeat_selection_calls=repeats, jobs_with_repeat=affected)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("fixed", type=Path)
    p.add_argument("jitter", type=Path)
    args = p.parse_args()
    print(json.dumps({k: analyze(v) for k, v in vars(args).items()}, indent=2))
