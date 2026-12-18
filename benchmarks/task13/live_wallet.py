"""Replay the 17E wallet with live selection and payment confirmation."""
import argparse
import getpass
import json
import os
from pathlib import Path

from branchlab.exact_json import dumps
from .live_procurement import Provider
from .tau_wallet import connections, extract, race, source
from .workloads import Stop


MODES = ("BL-Set", "T-2PL", "T-OCC", "T-Repair", "BL-Auto")


def decisions(spec, client):
    def invoke(event, context):
        value = context["inputs"][0]["value"]
        if event == "choose":
            prompt = ('Each voucher can be fully redeemed once. Return only {"supply":1} if all required '
                      'voucher IDs are available, otherwise {"supply":0}. A voucher is spent iff the ledger '
                      'has a row with that resource ID, supply=1 and units>0. Ignore other IDs.\n'
                      + dumps(dict(required=list(spec.demand), ledger=value)))
        elif event == "approve":
            prompt = ('Return only a flat JSON object of integers. Copy supply. For supply=1 copy cents '
                      'and all qty fields exactly. For supply=0 set cents and all qty fields to 0. '
                      'Keep every field.\n' + dumps(dict(supply=value["supply"], cents=spec.amount,
                      **{f"qty{k}": qty for k, qty in spec.demand.items()})))
        else:
            raise Stop("MODEL_FAILED", "unsupported wallet event")
        try:
            answer = json.loads(client.codex(prompt))
        except ValueError:
            raise Stop("MODEL_FAILED", "invalid wallet JSON") from None
        if (not isinstance(answer, dict) or any(type(x) is not int for x in answer.values())
                or answer != spec.provider(event, context)):
            raise Stop("MODEL_FAILED", "wallet decision failed validation")
        return answer
    return invoke


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--cases", nargs="+", choices=("split", "mixed"), default=["split", "mixed"])
    p.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    args = p.parse_args()
    tasks, data, book = source(args.upstream)
    key = os.environ.get("SEMCC_MODEL_KEY") or getpass.getpass("Model key: ")
    client = Provider(args.base, key, args.model, "codex")
    args.out.mkdir(exist_ok=True)
    for case in args.cases:
        actions, orders = extract(tasks, data, case == "mixed")
        for mode in (args.modes if case == "split" else reversed(args.modes)):
            path = args.out / f"{case}-{mode}.json"
            if path.exists():
                raise FileExistsError(path)
            print("start", case, mode, flush=True)
            with connections(True) as (db, _, _):
                result = race(db, mode, 0, actions, orders, data, book,
                              live=lambda spec: decisions(spec, client))
            result.update(case=case, model=args.model, api="codex", guards="fixed")
            with path.open("x") as out:
                json.dump(result, out)
            print(case, mode, result["span_s"], result["accepted"], flush=True)


if __name__ == "__main__":
    main()
