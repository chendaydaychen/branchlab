"""Reproduce the 14K paired latency figure and batch summaries from raw traces."""
import argparse
from collections import Counter, defaultdict
from math import ceil
import json
from pathlib import Path
from statistics import median


def records(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def p95(values):
    ordered = sorted(values)
    return ordered[ceil(.95 * len(ordered)) - 1]


def summarize_latency(path):
    groups = defaultdict(lambda: defaultdict(dict))
    for row in records(path):
        key = (row["scenario"], row["weight"], row.get("inventory", False), row["config"]["model_delay"])
        group = groups[key][row["trial"]]
        if (row["strategy"] in group or not row["oracle_pass"] or row["outcome"] != "COMMITTED"
                or any(w["status"] != "COMMITTED" for w in row["writers"])):
            raise ValueError("invalid paired sample")
        group[row["strategy"]] = row
    result = []
    for (scenario, weight, inventory, delay), pairs in sorted(groups.items()):
        modes = set(next(iter(pairs.values())))
        if any(set(pair) != modes for pair in pairs.values()):
            raise ValueError("unmatched strategies")
        stats = {}
        for mode in sorted(modes):
            jobs = [pair[mode] for pair in pairs.values()]
            differences = [pair[mode]["logical_total_ms"] - pair["T-OCC"]["logical_total_ms"]
                           for pair in pairs.values()]
            stats[mode] = dict(ms=median(j["logical_total_ms"] for j in jobs),
                               model_calls=median(j["model_calls"] for j in jobs),
                               minus_occ_ms=median(differences), paired_range=[min(differences), max(differences)])
        savings = [pair["baseline"]["logical_total_ms"] - pair["direct"]["logical_total_ms"] for pair in pairs.values()]
        result.append(dict(scenario=scenario, weight=weight, inventory=inventory, delay=delay,
                           pairs=len(pairs), stats=stats, paired_savings_ms=median(savings)))
    return result


def profile(path):
    groups = defaultdict(list)
    for job in records(path):
        if job["case"] != "carrier-valid" or job["strategy"] != "BL-Semantic":
            continue
        trace, = job["trace"]
        phases = defaultdict(float)
        phases["model"] = job["model_ms"]
        phases["initial_record"] = job["initial_execution_ms"] - trace["initial_callback_ms"]
        phases["initial_plan"] = job["initial_plan_ms"]
        for r in trace["rounds"]:
            for call in r["api"]:
                op = call["operation"]
                if op.startswith("begin_transaction"):
                    phase = "observe_" + r["status"].lower()
                elif op in ("advance_transaction_repair", "record_transaction_output", "finish_transaction_repair"):
                    phase = "repair_steps"
                else:
                    phase = "candidate_plan_and_activation"
                phases[phase] += call["ms"]
        phases["final_locks_through_commit"] = job["lock_hold_ms"]
        phases["other"] = job["logical_total_ms"] - sum(phases.values())
        for key, value in phases.items():
            groups[key].append(value)
    return {key: median(values) for key, values in groups.items()}


def summarize_arrivals(path):
    groups = defaultdict(list)
    for cohort in records(path):
        groups[cohort["strategy"], cohort["weight"]].append(cohort)
    result = []
    for (mode, weight), cohorts in sorted(groups.items()):
        jobs = [job for cohort in cohorts for job in cohort["rows"]]
        if not all(j["oracle_pass"] for j in jobs):
            raise ValueError("invalid order")
        committed = [j for j in jobs if j["outcome"] == "COMMITTED"]
        goodput = [sum(j["acknowledged_by_deadline"] for j in c["rows"]) / c["span_s"] for c in cohorts]
        result.append(dict(strategy=mode, weight=weight, batches=len(cohorts), outcomes=Counter(j["outcome"] for j in jobs),
                           on_time=sum(j["acknowledged_by_deadline"] for j in jobs), goodput=median(goodput),
                           p95_ack_ms=p95(j["arrival_to_ack_ms"] for j in committed) if committed else None,
                           repeated_calls_per_commit=sum(max(0, j["model_calls"]-2) for j in committed)/len(committed)
                           if committed else None, writer_p95_ms=p95(c["writer_ms"] for c in cohorts)))
    return result


def figure(sweep, path):
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 2, sharey=True, figsize=(8.6, 3.6), layout="constrained")
    for ax, weight, title in zip(axes, (20, 35), ("Carrier remains valid", "Carrier must change")):
        rows = [r for r in sweep if r["weight"] == weight and r["scenario"] == "F"]
        for mode, marker, label in (("baseline", "o", "Original"), ("direct", "s", "Direct certification")):
            values = [r["stats"][mode] for r in rows]
            y = [v["minus_occ_ms"] for v in values]
            error = [[abs(v["paired_range"][i]-v["minus_occ_ms"]) for v in values] for i in range(2)]
            ax.errorbar([r["delay"] for r in rows], y, yerr=error, marker=marker, label=label, capsize=3)
        ax.axhline(0, color="gray", linestyle="--", linewidth=1)
        ax.set(title=title, xlabel="Simulated inference time (ms)", xticks=[r["delay"] for r in rows])
    axes[0].set_ylabel("Paired latency difference vs. OCC (ms)")
    axes[0].legend(frameon=False)
    fig.savefig(path)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--figure", type=Path, required=True)
    args = parser.parse_args()
    report = dict(profile_14j_ms=profile(args.prior), sweep=summarize_latency(args.archive/"sweep.jsonl"),
                  depth=summarize_latency(args.archive/"depth.jsonl"),
                  arrivals=summarize_arrivals(args.archive/"arrivals.jsonl"),
                  point_orders=summarize_arrivals(args.archive/"point.jsonl"))
    args.out.write_text(json.dumps(report, indent=2)+"\n")
    figure(report["sweep"], args.figure)


if __name__ == "__main__":
    main()
