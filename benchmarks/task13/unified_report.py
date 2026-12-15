"""Audit matched procurement histories and render a mechanism comparison."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
from statistics import median


CASES = {
    "unchanged": ("No update", "N", "AX"),
    "irrelevant": ("Unused brand changed", "P", "AX"),
    "budget": ("Price within budget", "G", "AX"),
    "overweight": ("Only carrier invalid", "D", "AY"),
    "carrier-valid": ("Only server invalid", "F", "BX"),
    "carrier-invalid": ("Both invalid", "F", "BY"),
}
MODES = {
    "BL-Raw": ("Physical", 0, 0, 0),
    "C1": ("+ Pruning", 2, 0, 0),
    "C1+C2": ("+ Guards", 2, 3, 0),
    "BL-Unconditional": ("+ Replay", 2, 3, 0),
    "BL-Semantic": ("+ Reuse", 2, 3, 2),
}


def audit(job, delay):
    case, strategy = job["case"], job["strategy"]
    _, scenario, order = CASES[case]
    writes = [(w["change"], w["status"]) for w in job["writers"]]
    expected = [] if scenario == "N" else [(scenario, "COMMITTED")]
    if (job["outcome"] != "COMMITTED" or not job["oracle_pass"] or writes != expected
            or job["actual_business_rows"] != [[1001, *order]] or job["scenario"] != scenario
            or job["rows"] != 32 or job["engine"] != strategy or job["config"]["model_delay"] != delay):
        raise ValueError(f"unmatched task or incorrect order for {case} {strategy}")
    first = job["trace"][0]
    plan = first["initial_plan"]
    counts = (len(plan["pruning"]["rules"]), len(plan["svn"]["rules"]), len(plan["reuse"]["contracts"]))
    if counts != MODES[strategy][1:]:
        raise ValueError(f"unexpected mechanism settings for {strategy}")
    stats = first["effective_reads"]["stats"]
    calls = Counter(c["event"] for t in job["trace"] for c in t["calls"] if c["kind"] == "model")
    reused = [event for t in job["trace"] for r in t.get("rounds", [])
              for event, decision in r["decisions"] if decision == "REUSE_SEMANTIC"]
    return dict(case=case, strategy=strategy, trial=job["trial"], delay_ms=delay, order=order,
                seconds=round(job["logical_total_ms"]/1000, 6), server_calls=calls["L1"],
                carrier_calls=calls["L2"], model_calls=job["model_calls"], reused=" ".join(reused),
                restarts=job["whole_restarts"], repairs=job["local_repairs"],
                read_nodes=stats["ers_physical_node_count"],
                references=stats["effective_data_flow_data_reference_count"])


def plot(rows, path):
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap

    fig, ax = plt.subplots(figsize=(9, 4.5))
    fig.subplots_adjust(left=.245, right=.985, bottom=.14, top=.78)
    colors = ListedColormap(["#bde5dd", "#d9e7f6", "#f7e1c4"])
    matrix = []
    for i, case in enumerate(CASES):
        line = []
        for j, mode in enumerate(MODES):
            samples = [r for r in rows if r["case"] == case and r["strategy"] == mode]
            seconds = median(r["seconds"] for r in samples)
            calls = median(r["model_calls"] for r in samples)
            line.append(calls)
            ax.text(j, i, f"{seconds:.2f} s\n{calls:g} calls", ha="center", va="center", color="#163047")
        matrix.append(line)
    ax.imshow(matrix, cmap=colors, vmin=2, vmax=4, aspect="auto")
    ax.set_xticks(range(len(MODES)), [m[0] for m in MODES.values()])
    ax.set_yticks(range(len(CASES)), [c[0] for c in CASES.values()])
    ax.xaxis.tick_top()
    ax.tick_params(length=0, pad=6)
    ax.spines[:].set_visible(False)
    fig.suptitle("Procurement · end-to-end time and simulated model calls", fontweight="bold", y=.96)
    fig.text(.245, .045, f"32 candidates   /   {rows[0]['delay_ms']} ms per call   /   cumulative mechanisms")
    fig.savefig(path, metadata={"CreationDate": None})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    args = parser.parse_args()
    with args.history.open() as stream:
        rows = [audit(json.loads(line), args.delay) for line in stream]
    keys = {(r["trial"], r["case"], r["strategy"]) for r in rows}
    if not rows or len(keys) != len(rows) or len(keys) != (max(r["trial"] for r in rows)+1)*len(CASES)*len(MODES):
        raise ValueError("incomplete or duplicate cells")
    with args.out.with_suffix(".csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    plot(rows, args.out.with_suffix(".pdf"))


if __name__ == "__main__":
    main()
