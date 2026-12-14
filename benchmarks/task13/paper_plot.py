"""Render paired bootstrap intervals from the standalone replication."""
import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt


def plot(summary, out, recovery=False):
    filename = "main.jsonl" if recovery else "repeat.jsonl"
    groups = next(doc["groups"] for doc in summary if doc["file"] == filename)
    if recovery:
        data = {g["kind"]: g["semantic_goodput_ratio"] for g in groups}
        controls = {"T-OCC": "OCC", "compact": "Native semantic repair", "exact": "Exact reuse"}
    else:
        controls = {"T-OCC": "OCC", "T-2PL": "Relation-level 2PL", "restart": "Same graph + restart"}
        data = {g["kind"]: {k: g["paired"]["compact_over_" + k]["goodput"] for k in controls}
                for g in groups}
    fig, ax = plt.subplots(figsize=(7.2, 3.0), layout="constrained")
    ax.axvline(0, color="#626772", lw=1, linestyle="--")
    ax.set_axisbelow(True)
    ax.grid(axis="x", color="#e4e6eb")
    for offset, kind, label, color, marker in [
            (.14, "guard", "Guard remains true", "#11645f", "o"),
            (-.14, "move", "Selected key changes", "#a54512", "s")]:
        for i, control in enumerate(controls):
            item = data[kind][control]
            low, high = [(x-1)*100 for x in item["bootstrap95"]]
            center = (item["median"]-1)*100
            ax.errorbar(center, 2-i+offset, xerr=[[center-low], [high-center]],
                        color=color, fmt=marker, capsize=3, label=label if i == 0 else None)
    ax.set_yticks([2, 1, 0], list(controls.values()))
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
    parser.add_argument("--recovery", action="store_true")
    args = parser.parse_args()
    plot(json.loads(args.summary.read_text()), args.out, args.recovery)
