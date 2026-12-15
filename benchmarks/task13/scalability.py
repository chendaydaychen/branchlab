"""16B one-factor sweeps using the 16A capacity trials as the common center."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import subprocess
import sys

from .formal_comparison import STRATEGIES, metrics


CASES = [
    ("delay500", 4, "partial", 500),
    ("delay1000", 4, "partial", 1000),
    ("agents2", 2, "partial", 3000),
    ("agents8", 8, "partial", 3000),
    ("full", 4, "full", 3000),
    ("last", 4, "last", 3000),
]


def collect(root, upstream):
    root.mkdir(exist_ok=True)
    modes = list(STRATEGIES)
    for i, (name, size, level, delay) in enumerate(CASES):
        subprocess.run([sys.executable, "-m", "benchmarks.task13.shared_capacity",
                        "--upstream", upstream, "--out", root/name, "--sizes", str(size),
                        "--levels", level, "--delay", str(delay),
                        "--modes", *modes[i:], *modes[:i]], check=True)


def read_case(folder, trial, size, level, delay):
    primary = {"full": size, "partial": size//2, "last": 1}[level]
    for domain in ("airline", "warehouse"):
        capacities = [primary]
        if domain == "warehouse":
            capacities.append(size-primary if level == "partial" else 0)
        for mode in STRATEGIES:
            path = folder/f"{domain}-{size}-{level}-{mode}.json"
            b = json.loads(path.read_text())
            rows = b["rows"]
            engine = {"BL-Set": "BL-Semantic", "T-2PL-Wait": "T-2PL"}.get(mode, mode)
            if (not b["oracle_pass"] or b["mode"] != mode or b["domain"] != domain
                    or b["size"] != size or len(rows) != size or b["level"] != level
                    or b["capacities"] != capacities or b["delay"] != delay
                    or {j["job"] for j in rows} != set(range(size))
                    or any(j["config"]["deadline_s"] != 45 or j["engine"] != engine
                           or j["config"]["lock_timeout_ms"] != (45000 if engine == "T-2PL" else 3000)
                           for j in rows)):
                raise ValueError(f"mismatched run {path}")
            item = metrics(domain, trial, mode, rows, delay=delay)
            failures = Counter(j["outcome"] for j in rows if j["outcome"] != "COMMITTED")
            yield dict(source=folder.name, level=level, delay_ms=delay, **item,
                       primary_capacity=primary, total_capacity=sum(capacities),
                       declined=item["on_time"]-item["fulfilled"],
                       late=item["committed"]-item["on_time"],
                       failures=json.dumps(failures, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--center", type=Path, required=True, help="16A archive with r1 to r3")
    parser.add_argument("--upstream", type=Path, help="run missing cells before reporting")
    args = parser.parse_args()
    if args.upstream:
        collect(args.out, args.upstream)
    rows = []
    for trial in range(1, 4):
        rows.extend(read_case(args.center/f"r{trial}", trial, 4, "partial", 3000))
    for name, size, level, delay in CASES:
        rows.extend(read_case(args.out/name, 1, size, level, delay))
    with (args.out/"scalability.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
