"""Short paired retail batches at a fixed write rate and varying critical-write share."""
import argparse
from pathlib import Path
from random import Random

from .tau_native_stream import batch
from .tau_retail import REVISION, connections, dumps, load_source


MODES = ("focused", "T-SSI", "T-Cache", "T-OCC", "T-2PL")
REPAIR_MODES = ("focused", "history-batch", "locked-retry", "T-Cache")
PATTERNS = {
    0: ("irrelevant", "stock"),
    50: ("price", "irrelevant", "preferred", "stock"),
    100: ("price", "preferred"),
}


def schedule(share, seed):
    rng = Random(seed)
    pattern = PATTERNS[share]
    return [(5000*i + rng.randint(1, 4999), pattern[i % len(pattern)]) for i in range(12)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--repair-study", action="store_true")
    parser.add_argument("--shares", nargs="+", type=int, choices=PATTERNS)
    args = parser.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    args.out.mkdir(exist_ok=True)
    modes = REPAIR_MODES if args.repair_study else MODES
    for rotation, share in enumerate(args.shares or ((100, 50) if args.repair_study else PATTERNS)):
        writes = schedule(share, args.seed)
        for mode in modes[rotation:] + modes[:rotation]:
            path = args.out / f"mix-{args.seed}-{share}-{mode}.jsonl"
            if path.exists():
                continue
            with connections(True) as (db, writer, _):
                result = batch(db, writer, tasks, data, exchange, mode, 10000, 6, 3000, 45,
                               writer_interval=5000, schedule=writes)
            result.update(share=share, seed=args.seed, revision=REVISION)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(dumps(result)+"\n")
            tmp.replace(path)
            print(share, mode, [j["outcome"] for j in result["rows"]], flush=True)


if __name__ == "__main__":
    main()
