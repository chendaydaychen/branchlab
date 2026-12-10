"""Profile the retained SQL oracle on a real captured frame from a disposable DB."""
import argparse
import ast
import json
import os
from pathlib import Path
import re
import subprocess

import psycopg
from psycopg.types.json import Jsonb


BASELINE = "2d4f6fd6e16443b39ac402643dbf556959df1279"


def c_strings(fragment):
    return "".join(ast.literal_eval(s) for s in re.findall(r'"(?:\\.|[^"\\])*"', fragment))


def baseline_sql():
    def read(path):
        return subprocess.check_output(["git","show",f"{BASELINE}:{path}"],text=True)
    adapter = read("native/branchlab_g0.c").split("bl_g0_match_expression(",1)[1]
    matcher = c_strings(adapter.split("return psprintf(",1)[1].split("\n        row,filter",1)[0])
    match = matcher % ("v.value","q.dep->'filter'",*["v.value"]*6,"q.dep->'predicates'")
    body = read("native/final_commit.c").split('"WITH f AS MATERIALIZED',1)[1]
    body = '"WITH f AS MATERIALIZED'+body.split(",match,match,match,match)",1)[0]
    body = re.sub(r'BL_EXACT_JSON\((".*?")\)',lambda m:json.dumps(
        "(("+ast.literal_eval(m[1])+')::text COLLATE "C")'),body)
    return c_strings(body).replace("%s",match).replace("$1","(%(payload)s::jsonb)")


def run(db):
    settings = {k:db.execute("SELECT current_setting(%s)",(k,)).fetchone()[0]
                for k in ("jit","work_mem","shared_buffers","autovacuum","server_version")}
    receipt = db.execute("""SELECT transaction_id,graph,generation,mode,snapshot,certificate
        FROM branchlab_g0.commit_receipts WHERE mode='semantic_commit'
        ORDER BY jsonb_array_length(certificate->'external_row_evidence') DESC LIMIT 1""").fetchone()
    txn,graph,generation,mode,snapshot,certificate = receipt
    sql_ids = {row["sql_id"]:row["table_id"] for row in certificate["per_sql"]}
    frame = {}
    for row in certificate["external_row_evidence"]:
        rel = sql_ids[row["sql_id"]]
        frame[rel,json.dumps(row["row_id"],sort_keys=True)] = dict(
            table_id=rel,row_id=row["row_id"],value=row["new_value"],version_ref=row["new_token"])
    args = dict(transaction_id=str(txn),graph=graph,generation=generation,mode=mode,snapshot=snapshot,
                locks=certificate["locks"],frame=list(frame.values()))
    plans = []
    for _ in range(3):
        plan = db.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+baseline_sql(),
                          {"payload":Jsonb(args)}).fetchone()[0]
        plans.append(plan[0])
    return dict(graph=graph,frame_rows=len(frame),settings=settings,plans=plans,
                method="Retained SQL query, parameterized captured frame, isolated diagnostic outside timings")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output",required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as db:
        result = run(db)
    Path(args.output).write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
