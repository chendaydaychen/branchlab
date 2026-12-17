"""Time three disjoint mixed batches together, with synchronized agent starts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier

from .wallet_baselines import wallet
from .wallet_profile import profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--auto", action="store_true")
    parser.add_argument("--case", choices=("split", "mixed"), default="mixed")
    args = parser.parse_args()
    tasks, data, book = wallet.source(args.upstream)
    actions, orders = wallet.extract(tasks, data, args.case == "mixed")
    modes = ("BL-Set", "BL-Auto" if args.auto else "BL-Batch", "BL-Chain")

    def run(mode):
        with wallet.connections(True) as (db, _, _):
            row = wallet.race(db, mode, 3000, actions, orders, data, book, start_gate=gate)
        row.update(case=args.case, trial=trial)
        return row

    with args.out.open("x") as out, ThreadPoolExecutor(3) as pool:
        for trial in range(3):
            gate = Barrier(len(modes)*len(orders), timeout=45)
            for row in pool.map(run, modes[trial:] + modes[:trial]):
                print(json.dumps(row), file=out, flush=True)
                print(profile(row), flush=True)


if __name__ == "__main__":
    main()
