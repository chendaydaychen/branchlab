"""Plot median costs of the native graph sweeps."""
import csv
from pathlib import Path
from statistics import median
import sys

import matplotlib.pyplot as plt


def main(source):
    with source.open() as stream:
        rows = list(csv.DictReader(stream))
    fig, axes = plt.subplots(1, 3, figsize=(10, 3.2), layout="constrained")
    for ax, axis, field, metric, title, labels in zip(
        axes, ("size", "sharing", "guards"), ("rows", "consumers", "guards"),
        ("observation_ms", "mask_bytes", "predicate_ms"),
        ("Validation + propagation (ms)", "Bitmap payload (bytes)", "Predicate evaluation (ms)"),
        (("Full read set", "Pruned"), ("All edges",), ("All affected", "One affected")),
    ):
        data = [r for r in rows if r["axis"] == axis]
        ticks = sorted({int(r[field]) for r in data})
        for i, label in enumerate(labels):
            values = []
            for tick in ticks:
                group = [r for r in data if int(r[field]) == tick]
                if axis == "size":
                    group = [r for r in group if int(r["keep"]) == (tick if i == 0 else 1)]
                if axis == "guards":
                    group = [r for r in group if r["change"] == ("all" if i == 0 else "one")]
                samples = [float(r[metric]) for r in group]
                if len(samples) != 3:
                    raise ValueError(f"expected three trials for {axis} {tick} {label}")
                values.append(median(samples))
            ax.plot(range(len(ticks)), values, marker="os"[i], color=("#50698c", "#00836b")[i], label=label)
        if axis != "sharing":
            ax.set_yscale("log")
            ax.legend(frameon=False, loc="upper left", fontsize=9)
        else:
            ax.set_ylim(bottom=0)
        ax.set_xticks(range(len(ticks)), ticks)
        ax.set_title(title, fontsize=11)
        ax.set_xlabel({"size": "Rows", "sharing": "Consumers", "guards": "Installed guards"}[axis])
        ax.grid(axis="y", alpha=.25)
        ax.spines[["top", "right"]].set_visible(False)
    fig.savefig(source.with_suffix(".pdf"), metadata={"CreationDate": None})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
