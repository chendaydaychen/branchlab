"""Short retail cohorts with writes continuing past the last agent deadline."""
import argparse
from collections import Counter
import json
from pathlib import Path
from random import Random

from .tau_mix import REVISION, connections, dumps, load_source
from .tau_native_stream import batch


def updates(share):
    rng = Random(0)
    pattern = {
        25: ("price", "irrelevant", "stock", "irrelevant", "preferred", "stock", "irrelevant", "stock"),
        50: ("price", "irrelevant", "preferred", "stock"),
        75: ("price", "irrelevant", "preferred", "price", "preferred", "stock", "price", "preferred"),
    }[share]
    return [(i*4000 + rng.randint(1, 3999), pattern[i % len(pattern)]) for i in range(16)]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--compare-retry", action="store_true")
    args = p.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    args.out.mkdir(exist_ok=True)
    results = []
    cases = [(16, 50)] if args.compare_retry else [(4, 50), (4, 25), (4, 75), (8, 50), (16, 50)]
    for k, (size, share) in enumerate(cases):
        modes = ["locked-retry", "T-Cache"]
        if k == 0:
            modes += ["focused", "T-OCC", "T-SSI", "T-2PL"]
        if args.compare_retry:
            modes = ["locked-retry", "point-retry"]
        for mode in reversed(modes) if k % 2 else modes:
            path = args.out / f"live-{size}-{share}-{mode}.json"
            schedule = updates(share)
            if not path.exists():
                with connections(True) as (db, writer, _):
                    result = batch(db, writer, tasks, data, exchange, mode, 16000//size, size, 3000, 45,
                                   writer_interval=4000, schedule=schedule, workers=size)
                result.update(revision=REVISION, size=size, share=share)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(dumps(result)+"\n")
                tmp.replace(path)
            b = json.loads(path.read_text())
            rows, writers = b["rows"], b["writers"]
            if (b["mode"] != mode or b["share"] != share or b["revision"] != REVISION or b["delay"] != 3000
                    or b["deadline"] != 45 or len(rows) != size or not all(j["oracle_pass"] for j in rows)
                    or [(w["offset_ms"], w["change"]) for w in writers] != schedule
                    or max(j["arrival_ns"] for j in rows)+45*10**9 >= b["epoch_ns"]+schedule[-1][0]*10**6):
                raise ValueError(f"invalid window {path}")
            good = [j for j in rows if j["outcome"] == "COMMITTED" and j["acknowledged_by_deadline"]]
            row = dict(size=size, share=share, mode=mode, on_time=len(good), per_second=len(good)/64,
                       outcomes=Counter(j["outcome"] for j in rows), calls=sum(j["model_calls"] for j in rows),
                       locked=sum(t.get("locked_retry", False) for j in rows for t in j["trace"]),
                       writer_max_ms=max(w["latency_ms"] for w in writers),
                       writes_by_64s=sum(w["offset_ms"]+w["latency_ms"] <= 64000 for w in writers))
            results.append(row)
            print(row, flush=True)
    (args.out / "summary.json").write_text(json.dumps(results, indent=2)+"\n")


if __name__ == "__main__":
    main()
