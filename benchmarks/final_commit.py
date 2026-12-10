"""Independent finalization trials, including real physical COMMIT."""
import argparse
from math import ceil
import os
import platform
from statistics import median
from time import perf_counter

import psycopg

from branchlab.exact_json import dumps
from examples.final_commit import order, raw_trial


def summarize(samples):
    latency = sorted(v["total_ms"] for v in samples)
    return dict(count=len(samples), median_ms=median(latency), p95_ms=latency[ceil(.95*len(latency))-1],
                commits=sum(v["status"]=="COMMITTED" for v in samples),
                refusals=sum(v["refusals"] for v in samples), writes=sum(v["writes"] for v in samples),
                model_calls=sum(v["model_calls"] for v in samples))


def extract(trial, preparation_ms=None):
    outcome = trial["outcome"]
    repair = "final_attempts" in outcome
    results = outcome["final_attempts"] if repair else [outcome]
    preparations = outcome["preparations"] if repair else []
    rounds = [r for p in preparations for r in p["rounds"]]
    calls = [c for r in rounds for c in r["model_calls"]]
    plans = [c for r in rounds for c in r["plan_calls"]]
    total = sum(r["total_ms"] for r in rounds) + sum(r["client_total_ms"] for r in results)
    return dict(status=outcome["status"], total_ms=total, setup_and_trial_ms=preparation_ms,
                writes=sum(len(r.get("publication",[])) for r in results), model_calls=len(calls),
                model_ms=sum(c["ms"] for c in calls), plan_calls=len(plans), plan_ms=sum(c["ms"] for c in plans),
                repair_activations=sum("activation" in r for r in rounds),
                refusals=sum(r["status"]!="COMMITTED" for r in results),
                history_json_bytes=trial.get("history_json_bytes"),
                final_attempts=[dict(status=r["status"], snapshot=r.get("snapshot") or
                                     r.get("final_read_certificate",{}).get("snapshot"),
                                     timings=r.get("timings"), client_ms=r["client_total_ms"],
                                     physical_commit_ms=r["physical_commit_ms"]) for r in results],
                preparation_rounds=[dict(ms=r["total_ms"], model_calls=r["model_calls"], plan_calls=r["plan_calls"],
                                         api_calls=r["api_calls"]) for r in rounds])


def run(db, repetitions):
    cases = {}
    workloads = [
        ("rows10_writes1", (10,1,"none","strict_version")),
        ("rows100_writes10", (100,10,"none","strict_version")),
        ("rows1000_writes1", (1000,1,"none","strict_version")),
        ("same_value_strict", (100,1,"same_value","strict_version")),
        ("same_value_exact", (100,1,"same_value","exact_refresh")),
        ("noncore_exact", (100,1,"noncore","exact_refresh")),
        ("key_collision", (10,1,"collision","strict_version")),
    ]
    for name,args in workloads:
        samples = []
        for i in range(repetitions+1):
            staged_at = perf_counter()
            trial = raw_trial(db,*args)
            if i:
                samples.append(extract(trial,(perf_counter()-staged_at)*1000))
        cases[name] = dict(samples=samples,summary=summarize(samples))
    for scenario in ("semantic_true","two_rounds"):
        policies = {"conditional":[],"eager":[]}
        for i in range(repetitions+1):
            for strategy in (("conditional","eager") if i%2==0 else ("eager","conditional")):
                started = perf_counter()
                trial = order(db,scenario,strategy)
                if i:
                    policies[strategy].append(extract(trial,(perf_counter()-started)*1000))
        for strategy,samples in policies.items():
            cases[f"{scenario}_{strategy}"] = dict(samples=samples,summary=summarize(samples))
    return dict(postgres=db.execute("SELECT version()").fetchone()[0],platform=platform.platform(),
                repetitions=repetitions,warmup=1,method="Independent graph and table per sample; real publication and COMMIT",
                cases=cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = run(db,args.repetitions)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result)+"\n")
