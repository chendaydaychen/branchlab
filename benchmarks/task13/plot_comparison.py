"""Plot the capacity rounds from the audited 16A comparison CSV."""
import csv
from pathlib import Path
from statistics import median
import sys

import matplotlib.pyplot as plt
from matplotlib.ticker import MultipleLocator


def main(source):
    with source.open() as stream:
        rows = list(csv.DictReader(stream))
    strategies = ["OCC", "2PL", "SSI", "OCC+Cache", "Semantic"]
    colors = ["#71849c"]*4 + ["#007b6b"]
    fig, axes = plt.subplots(1, 3, figsize=(10, 2.8), sharey=True, layout="constrained")
    for ax, domain, metric, label in zip(
        axes, ("airline", "warehouse", "airline"),
        ("batch_s", "batch_s", "calls"),
        ("Airline · batch time (s)", "Warehouse · batch time (s)", "Both · model calls per batch"),
    ):
        for i, strategy in enumerate(strategies):
            samples = [r for r in rows if r["workload"] == domain and r["strategy"] == strategy]
            if len(samples) != 3 or any(r["on_time"] != "4" for r in samples):
                raise ValueError(f"incomplete group {strategy} {domain}")
            values = [float(r[metric]) for r in samples]
            center = median(values)
            if metric == "calls":
                counts = {float(r["calls"]) for r in rows if r["strategy"] == strategy
                          and r["workload"] in ("warehouse", "airline")}
                if counts != {center}:
                    raise ValueError("call counts vary by domain or round")
            ax.barh(i, center, color=colors[i], height=.58)
            if metric == "batch_s":
                ax.plot([min(values), max(values)], [i, i], color="#112f42", marker="|", ms=7)
            ax.text(center+.75, i, f"{center:.2f}" if metric == "batch_s" else str(int(center)),
                    va="center", fontsize=9)
        ax.set_xlim(0, 30 if metric == "batch_s" else 24)
        ax.xaxis.set_major_locator(MultipleLocator(5))
        ax.set_title(label, fontsize=11, loc="left")
        ax.set_axisbelow(True)
        ax.grid(axis="x", color="#e3e8ec")
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0, pad=5)
    axes[0].set_yticks(range(len(strategies)), strategies)
    axes[0].invert_yaxis()
    fig.savefig(source.with_suffix(".pdf"), metadata={"CreationDate": None})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
