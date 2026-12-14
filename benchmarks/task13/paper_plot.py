"""Render paired bootstrap intervals from the standalone replication."""
import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt


def plot(summary, out):
    groups = next(doc["groups"] for doc in summary if doc["file"] == "repeat.jsonl")
    data = {g["kind"]: g["paired"] for g in groups}
    fig, ax = plt.subplots(figsize=(7.2, 3.0), layout="constrained")
    ax.axvline(0, color="#626772", lw=1, linestyle="--")
    ax.set_axisbelow(True)
    ax.grid(axis="x", color="#e4e6eb")
    for offset, kind, label, color, marker in [
            (.14, "guard", "Guard remains true", "#11645f", "o"),
            (-.14, "move", "Selected key changes", "#a54512", "s")]:
        for i, control in enumerate(("T-OCC", "T-2PL", "restart")):
            item = data[kind]["compact_over_" + control]["goodput"]
            low, high = [(x-1)*100 for x in item["bootstrap95"]]
            center = (item["median"]-1)*100
            ax.errorbar(center, 2-i+offset, xerr=[[center-low], [high-center]],
                        color=color, fmt=marker, capsize=3, label=label if i == 0 else None)
    ax.set_yticks([2, 1, 0], ["OCC", "Relation-level 2PL", "Same graph + restart"])
    ax.set_ylim(-.45, 2.5)
    ax.legend(loc="lower center", bbox_to_anchor=(.5, 1), ncol=2, frameon=False)
    ax.set_xlabel("Paired goodput change vs. control (%, median and 95% bootstrap CI)")
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    fig.savefig(out, dpi=240)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    plot(json.loads(args.summary.read_text()), args.out)
