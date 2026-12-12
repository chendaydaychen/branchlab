"""Summarize node3 cohorts and render throughput, deadline and latency curves."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
import json

from .report import distribution, manifest

LABELS = {"T-2PL": "Strict relation 2PL", "T-OCC": "OCC", "BL-Semantic": "Semantic"}


def summarize(files):
    groups = defaultdict(list)
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            sample = json.loads(line)
            if sample["host"] != "node3" or not all(row["oracle_pass"] for row in sample["rows"]):
                raise ValueError("unexpected host or invalid durable output")
            key = (sample["conflict"], sample["concurrency"], sample["model_delay_ms"], sample["plan_delay_ms"])
            groups[key].append(sample)
    results = []
    for (conflict, workers, model, plan), cohorts in sorted(groups.items()):
        engines = {}
        for engine in LABELS:
            trials = [c for c in cohorts if c["engine"] == engine]
            if {c["trial"] for c in trials} != {0, 1, 2} or len(trials) != 3:
                raise ValueError("expected three distinct cohorts per strategy")
            jobs = [r for t in trials for r in t["rows"]]
            writers = [t["writer"] for t in trials if t["writer"]]
            engines[engine] = dict(
                cohorts=len(trials), jobs=len(jobs), outcomes=Counter(r["outcome"] for r in jobs),
                on_time=sum(r["acknowledged_by_deadline"] for r in jobs)/len(jobs),
                throughput=distribution(t["committed_per_s"] for t in trials),
                agent_ms=distribution(r["arrival_to_ack_ms"] for r in jobs if r["outcome"]=="COMMITTED"),
                attempted_agent_ms=distribution(r["arrival_to_ack_ms"] for r in jobs),
                writer_ms=distribution((w["end_ns"]-w["arrival_ns"])/1e6 for w in writers if w["status"]=="COMMITTED"),
                writer_outcomes=Counter(w["status"] for w in writers),
                model_calls=sum(r["model_calls"] for r in jobs), plan_calls=sum(r["plan_calls"] for r in jobs),
                restarts=sum(r["whole_restarts"] for r in jobs), repairs=sum(r["local_repairs"] for r in jobs),
                trials=[dict(index=t["trial"], outcomes=t["outcomes"], on_time=t["on_time"],
                             throughput=t["committed_per_s"], writer=t["writer"]) for t in trials])
        results.append(dict(conflict=conflict, workers=workers, model_delay_ms=model, plan_delay_ms=plan,
                            engines=engines))
    return dict(raw=[manifest(path) for path in files], groups=results)


def plot(report, path):
    import matplotlib.pyplot as plt
    fig, grid = plt.subplots(2, 4, figsize=(15, 6), layout="constrained")
    for row, conflict in enumerate((False, True)):
        cases = [g for g in report["groups"] if g["conflict"] == conflict and g["plan_delay_ms"] == 0]
        axis = grid[row]
        for engine, label in LABELS.items():
            xs = [g["workers"] for g in cases]
            ys = [g["engines"][engine] for g in cases]
            axis[0].plot(xs, [100*y["on_time"] for y in ys], "o-", label=label)
            axis[1].plot(xs, [y["throughput"]["median"] for y in ys], "o-")
            axis[2].plot(xs, [y["agent_ms"]["p95"]/1000 if y["agent_ms"] else float("nan") for y in ys], "o-")
            if conflict:
                axis[3].plot(xs, [y["writer_ms"]["p95"] if y["writer_ms"] else float("nan") for y in ys], "o-")
        for ax, title in zip(axis, ("On-time commits (%)", "Valid commits/s", "Agent P95 (s)", "Writer P95 (ms)")):
            ax.set_title(title)
            ax.set_xticks([1, 4, 8])
            ax.set_xlabel("Agent workers")
            ax.grid(alpha=.22)
        axis[0].set_ylabel("External update" if conflict else "No external update")
        axis[0].set_ylim(0, 105)
        if conflict:
            axis[3].set_yscale("log")
        else:
            axis[3].axis("off")
            handles, labels = axis[0].get_legend_handles_labels()
            axis[3].legend(handles, labels, loc="center")
    fig.suptitle("node3 | Shared four-branch workload | 250 ms per model call")
    fig.savefig(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    report = summarize(args.raw)
    args.out.write_text(json.dumps(report, indent=2)+"\n", encoding="utf-8")
    if args.plot:
        plot(report, args.plot)
