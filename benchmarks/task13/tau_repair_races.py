"""Recheck a repaired retail quote when a second writer acts before final certification."""
import argparse
from copy import deepcopy
from pathlib import Path

from .tau_native import RetailWorkflow
from .tau_retail import PREFERRED, PRODUCTS, connections, dumps, load_source, sample


class LateChange:
    def __init__(self, kind):
        self.kind = kind
        self.applied = False

    def __call__(self, db, writer, schema):
        def inject(_):
            if self.applied:
                return
            with writer.transaction():
                if self.kind == "second-price":
                    writer.execute(f"UPDATE {schema}.prices SET cents=cents+100 WHERE id='7747408585'")
                elif self.kind == "restock":
                    writer.execute(f"UPDATE {schema}.variants SET available=1 WHERE id=%s", (PREFERRED,))
                else:
                    writer.execute(f"INSERT INTO {schema}.variants SELECT '0000000001', product, options, 1 "
                                   f"FROM {schema}.variants WHERE id=%s", (PREFERRED,))
                    writer.execute(f"INSERT INTO {schema}.prices SELECT '0000000001', product, cents "
                                   f"FROM {schema}.prices WHERE id=%s", (PREFERRED,))
            self.applied = True
        return inject

    def expected(self, fixture, action):
        if not self.applied:
            raise ValueError("missing writer after activation")
        if self.kind == "second-price":
            fixture["products"][PRODUCTS[1]]["variants"]["7747408585"]["price"] += 1
            return
        variants = fixture["products"][PRODUCTS[0]]["variants"]
        item = PREFERRED
        if self.kind == "new-key":
            item = "0000000001"
            variants[item] = dict(deepcopy(variants[PREFERRED]), item_id=item)
        variants[item]["available"] = True
        action.update(item_ids=["1151293680", "4983901480"], new_item_ids=[item, "7747408585"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    tasks, data, exchange = load_source(a.upstream)
    with a.out.open("x") as out:
        for kind in ("second-price", "restock", "new-key"):
            for index, task in enumerate(tasks):
                with connections(True) as (db, writer, _):
                    row = sample(db, writer, index, task, data, exchange, "BL-Semantic", "price", 1,
                                 workflow=RetailWorkflow(focused_task=index), after_activation=LateChange(kind))
                statuses = [c["status"] for t in row["trace"] for c in t["certificates"]]
                if "REFRESH_REQUIRED" not in statuses or statuses[-1] != "COMMITTED":
                    raise ValueError("stale candidate was not refused")
                out.write(dumps(dict(row, late_change=kind))+"\n")
                out.flush()
