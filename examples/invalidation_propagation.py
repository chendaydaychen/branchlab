"""Independent order graphs, real external commits, native conditional propagation."""
import json
import os

import psycopg

from examples.conflict_validation import run as run_rounds, SCENARIOS


def run(db):
    result=run_rounds(db,propagate=True,scenarios=[("no update",[])]+SCENARIOS)
    extra=run_rounds(db,propagate=True,unfiltered=True,scenarios=[
        ("unfiltered L1 false and S3 true",[("servers","price=12000,weight=20","id='A'")]),
        ("unfiltered two independent failures",[("servers","price=12000,weight=35","id='A'"),
                                                ("logistics","max_weight=25","id='X'")])])
    for case in extra["cases"]: case["unfiltered_Q1"]=True
    result["cases"].extend(extra["cases"])
    result["method"]="independent real histories and external commits; one native RR validation plus execution-result propagation per round"
    return result


if __name__=="__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        print(json.dumps(run(db),ensure_ascii=False,indent=2))
