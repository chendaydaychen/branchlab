"""Exercise shared evaluation and publication on a disposable PostgreSQL database."""

import json
import os
from uuid import uuid4

import psycopg

from branchlab import grouped_cleaning_runtime as cleaning
from branchlab.repair_runtime import install_tracking
from branchlab.workflow_contracts import Contract


def main():
    dsn = os.environ.get("BRANCHLAB_TASK_DSN")
    if not dsn:
        raise SystemExit("Set BRANCHLAB_TASK_DSN to a disposable PostgreSQL database.")

    scope = "demo_" + uuid4().hex
    refs = {name: f"{scope}.{name}" for name in ("customer", "orders")}
    contract = Contract("grouped_cleaning", (("nulls", "eq", 0),), "mean_deviation", "min")
    plans = [("fill_20", {1: 20}), ("fill_30", {1: 30})]
    confirmed = cleaning.intent(1, plans, contract)

    with psycopg.connect(dsn) as db:
        db.execute(f"CREATE SCHEMA {scope}")
        db.execute(f"""CREATE TABLE {refs['customer']} (
            c_w_id int, c_d_id int, c_id int, c_balance numeric(12,2),
            PRIMARY KEY (c_w_id, c_d_id, c_id))""")
        db.execute(f"""CREATE TABLE {refs['orders']} (
            o_w_id int, o_d_id int, o_id int, o_c_id int, o_note text,
            PRIMARY KEY (o_w_id, o_d_id, o_id))""")
        db.execute(f"INSERT INTO {refs['customer']} VALUES (1,1,1,20),(1,1,2,NULL)")
        db.execute(f"INSERT INTO {refs['orders']} VALUES (1,1,1,1,NULL),(1,1,2,2,NULL)")
        cleaning.setup(db)
        db.execute("INSERT INTO wf_control.scopes(scope) VALUES (%s)", (scope,))
        install_tracking(db, scope, refs)
        db.commit()

        prepared = cleaning.prepare(db, scope, scope, refs, 1, plans, contract, confirmed)
        if not prepared["prepared"]:
            raise RuntimeError(prepared)
        checkpoint = prepared["checkpoint"]
        db.commit()

        with psycopg.connect(dsn) as writer:
            writer.execute(f"UPDATE {refs['orders']} SET o_note='external update' WHERE o_id=2")

        receipt = cleaning.publish(db, scope, refs)
        actual = db.execute(f"""SELECT c_balance, o_note FROM {refs['customer']}
            JOIN {refs['orders']} ON (c_w_id,c_d_id,c_id)=(o_w_id,o_d_id,o_c_id)
            WHERE o_id=2""").fetchone()
        if not receipt["published"] or not receipt["version_changed"] or actual != (20, "external update"):
            raise RuntimeError(f"Unexpected publication: {receipt}, row={actual}")
        db.commit()
        print(json.dumps({"candidates": checkpoint["observed"], "receipt": receipt}, indent=2))


if __name__ == "__main__":
    main()
