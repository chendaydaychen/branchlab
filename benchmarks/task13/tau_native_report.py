"""Verify the native retail traces and plot on-time goodput at each arrival rate."""
import argparse
from collections import Counter
import json
from math import ceil
from pathlib import Path
from statistics import median


def p95(values):
    return sorted(values)[ceil(.95*len(values))-1] if values else None


def summarize(root):
    modes = ("T-OCC", "T-2PL", "BL-Raw", "C1", "C1+C2", "BL-Semantic")
    expected_replay = {"price": ["proposal"], "preferred": ["keyboard", "proposal"]}
    samples = list(map(json.loads, (root/"main.jsonl").read_text().splitlines()))
    samples.extend(map(json.loads, (root/"raw.jsonl").read_text().splitlines()))
    keys = {(r["trial"], r["task_index"], r["change"], r["engine"]) for r in samples}
    expected = {(0, i, c, m) for i in range(2) for c in ("none", "irrelevant", "stock", *expected_replay) for m in modes}
    if keys != expected or len(keys) != len(samples):
        raise ValueError("unmatched task or strategy")
    results = {}
    traces = []
    for r in samples:
        if not (r["oracle_pass"] and r["acknowledged_by_deadline"] and r["config"]["model_delay"] == 3000):
            raise ValueError("single-task audit")
        if r["engine"] != "BL-Semantic":
            continue
        t, = r["trace"]
        replay = [c["event"] for c in t["calls"] if c["kind"] == "model"][3:]
        if replay != expected_replay.get(r["change"], []):
            raise ValueError((r["change"], replay))
        decisions = [pair for rd in t["rounds"] for pair in rd["decisions"]]
        stats = t["effective_reads"]["stats"]
        traces.append(dict(task=r["task_index"], change=r["change"], replay=replay,
                           decisions=decisions, confirmations=len(r["confirmations"]),
                           full_nodes=stats["original_distinct_read_node_count"],
                           effective_nodes=stats["ers_physical_node_count"],
                           final_statuses=[c["status"] for c in t["certificates"]]))
    for case in ("none", "irrelevant", "stock", *expected_replay):
        results[case] = {}
        for mode in modes:
            jobs = [r for r in samples if r["change"] == case and r["engine"] == mode]
            results[case][mode] = dict(ms=median(r["logical_total_ms"] for r in jobs),
                                       calls=[r["model_calls"] for r in jobs],
                                       writer_ms=median(r["writer_ms"] for r in jobs) if case != "none" else None)
    batches = list(map(json.loads, (root/"stream.jsonl").read_text().splitlines()))
    if len(batches) != 6 or {(b["mode"], b["interval"]) for b in batches} != {
            (m, n) for m in ("T-2PL", "T-OCC", "BL-Semantic") for n in (1500, 4000)}:
        raise ValueError("missing scheduled cohort")
    stream = []
    for b in batches:
        jobs = b["rows"]
        if len(jobs) != 12 or len(b["writers"]) != 12 or not all(j["oracle_pass"] for j in jobs):
            raise ValueError("incomplete or unaudited batch")
        on_time = sum(j["acknowledged_by_deadline"] for j in jobs)
        stream.append(dict(mode=b["mode"], interval=b["interval"], on_time=on_time, goodput=on_time/b["span_s"],
                           outcomes=Counter(j["outcome"] for j in jobs),
                           p95_ack_ms=p95([j["arrival_to_ack_ms"] for j in jobs if j["outcome"] == "COMMITTED"]),
                           p95_writer_ms=p95([w["latency_ms"] for w in b["writers"]])))
    return dict(ablation=results, native_traces=traces, stream=stream)


def figure(stats, path):
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(5.4, 3.6), layout="constrained")
    for mode, marker, name in (("T-2PL", "^", "Relation-level 2PL"), ("T-OCC", "o", "OCC"),
                               ("BL-Semantic", "s", "Native semantic repair")):
        rows = [r for r in stats["stream"] if r["mode"] == mode]
        ax.plot([1000/r["interval"] for r in rows], [r["goodput"] for r in rows], marker=marker, label=name)
    ax.set(xlabel="Scheduled arrivals (orders/s)", ylabel="Audited on-time orders/s", ylim=(0,None))
    ax.legend(frameon=False)
    fig.savefig(path)
    plt.close(fig)


def trace_figure(traces, path):
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 2, figsize=(7.8, 3.2), layout="constrained")
    for ax, case, title in zip(axes, ("price", "preferred"), ("Thermostat price rises", "Preferred keyboard restocked")):
        trace = next(r for r in traces if r["task"] == 0 and r["change"] == case)
        ax.set(xlim=(0, 1), ylim=(0, 1), title=title)
        ax.axis("off")
        for event, name, x, y in (("keyboard", "Keyboard", .24, .81), ("thermostat", "Thermostat", .76, .81),
                                  ("proposal", "Itemized quote", .5, .40)):
            rerun = event in trace["replay"]
            ax.text(x, y, name + ("\nrecompute" if rerun else "\nreuse"), ha="center", va="center",
                    bbox=dict(boxstyle="round,pad=.4", fc="#fce2cf" if rerun else "#dbefe8", ec="#52616b"))
            if event != "proposal":
                ax.annotate("", xy=(.5, .52), xytext=(x, .68), arrowprops=dict(arrowstyle="->", color="#52616b"))
        ax.annotate("", xy=(.5, .15), xytext=(.5, .28), arrowprops=dict(arrowstyle="->", color="#52616b"))
        ax.text(.5, .08, "Reconfirm and commit", ha="center")
    fig.savefig(path)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--figure", type=Path, required=True)
    parser.add_argument("--traces", type=Path, required=True)
    args = parser.parse_args()
    result = summarize(args.archive)
    args.out.write_text(json.dumps(result, indent=2)+"\n")
    figure(result, args.figure)
    trace_figure(result["native_traces"], args.traces)
