"""Render 16B on-time decision rates and completion counts."""
import csv
from pathlib import Path
from statistics import median
import sys

import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap


def main(source):
    with source.open() as stream:
        rows = list(csv.DictReader(stream))
    strategies = ["OCC", "2PL", "SSI", "OCC+Cache", "Semantic"]
    panels = [
        ("Agents", ["agents2", "center", "agents8"], ["2", "4", "8"]),
        ("Primary capacity", ["last", "center", "full"], ["1", "2", "4"]),
        ("Inference (s)", ["delay500", "delay1000", "center"], ["0.5", "1", "3"]),
    ]
    colors = LinearSegmentedColormap.from_list("rate", ["#f1f5f8", "#9fd4ce", "#00615b"])
    fig, axes = plt.subplots(2, 3, figsize=(10, 5.7))
    fig.subplots_adjust(left=.16, right=.985, bottom=.14, top=.86, wspace=.12, hspace=.36)
    for domain, group in zip(("airline", "warehouse"), axes):
        samples = {}
        for row in rows:
            if row["workload"] == domain:
                case = "center" if row["source"] in ("r1", "r2", "r3") else row["source"]
                samples.setdefault((row["strategy"], case), []).append(row)
        for col, (title, cases, labels) in enumerate(panels):
            ax = group[col]
            rates = []
            for i, strategy in enumerate(strategies):
                line = []
                for j, case in enumerate(cases):
                    records = samples[strategy, case]
                    if len(records) != (3 if case == "center" else 1):
                        raise ValueError(f"unexpected trials for {case} {strategy}")
                    rate = median(float(r["on_time_per_s"]) for r in records)
                    line.append(rate)
                    done = sum(int(r["on_time"]) for r in records)
                    total = sum(int(r["requests"]) for r in records)
                    value = f"{rate:.3f}" if done == total else f"{rate:.3f}\n({done}/{total})"
                    ax.text(j, i, value, ha="center", va="center", fontsize=9,
                            color="white" if rate > (.46 if col < 2 else 1.14) else "#112c3c")
                rates.append(line)
            ax.imshow(rates, aspect="auto", cmap=colors, vmin=0, vmax=.65 if col < 2 else 1.65)
            ax.set_xticks(range(3), labels)
            ax.set_yticks(range(5), strategies if col == 0 else [""]*5)
            ax.tick_params(length=0, pad=5)
            ax.spines[:].set_visible(False)
            if domain == "airline":
                ax.set_title(title, fontsize=11, pad=9)
            if col == 0:
                ax.set_ylabel(domain.title(), fontweight="bold", labelpad=10)
    fig.suptitle("On-time decisions per second", fontsize=14, fontweight="bold")
    fig.text(.5, .038, "Counts show incomplete batches. Each column group has its own color scale.",
             ha="center", fontsize=9)
    fig.savefig(source.with_suffix(".pdf"), metadata={"CreationDate": None})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
