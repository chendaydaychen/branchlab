"""Matched staged orders measured through acknowledged physical COMMIT."""
import argparse
from math import ceil
import os
import platform
from statistics import median
from time import perf_counter

import psycopg

from branchlab.exact_json import dumps
from examples.semantic_commit import MODES, SCENARIOS, run


def sample(evidence, full_trial_ms):
    outcome = evidence["outcome"]
    attempts = outcome.get("final_attempts",[outcome])
    preparations = outcome.get("preparations",[])
    rounds = [r for p in preparations for r in p["rounds"]]
    return {
        "status":outcome["status"],"wall_ms":evidence["wall_ms"],"setup_and_trial_ms":full_trial_ms,
        "generation":evidence["state"]["generation"],"starts":evidence["state"]["attempts_started"],
        "business_rows":evidence["business_rows"],"history_json_bytes":evidence["history_json_bytes"],
        "initial_model_calls":len(evidence["initial_model_calls"]),
        "initial_plan_calls":evidence["initial_plan_calls"],"refresh_model_calls":len(evidence["model_calls"]),
        "refresh_plan_calls":[c for r in rounds for c in r["plan_calls"]],
        "preparation_rounds":[{"ms":r["total_ms"],"model_calls":r["model_calls"],"api_calls":r["api_calls"]} for r in rounds],
        "final_attempts":[{
            "status":a["status"],"client_total_ms":a.get("client_total_ms"),"physical_commit_ms":a.get("physical_commit_ms"),
            "timings":a.get("timings"),"semantic_timings":a.get("final_read_certificate",{}).get("semantic_timings_ms"),
            "semantic_counts":a.get("final_read_certificate",{}).get("semantic_counts"),
            "semantic_reason":a.get("final_read_certificate",{}).get("semantic_reason"),
            "snapshot":a.get("final_read_certificate",{}).get("snapshot"),
        } for a in attempts],
    }


def summarize(samples):
    values = sorted(s["wall_ms"] for s in samples)
    return dict(count=len(values),median_ms=median(values),p95_ms=values[ceil(.95*len(values))-1],
                commits=sum(s["status"]=="COMMITTED" for s in samples),
                refusals=sum(a["status"]!="COMMITTED" for s in samples for a in s["final_attempts"]),
                activated_generations=sum(s["generation"] for s in samples),
                refresh_model_calls=sum(s["refresh_model_calls"] for s in samples),
                refresh_plan_calls=sum(len(s["refresh_plan_calls"]) for s in samples))


def run_suite(db, repetitions):
    workloads = [
        (scenario,scenario=="two_rounds",0) for scenario in SCENARIOS
    ] + [("pruned",True,0),("guarded",True,0),("joint",True,0),("false",True,0),
         ("guarded",False,8),("guarded",False,98),("guarded",False,998)]
    cases = {}
    for scenario,repair,extra_servers in workloads:
        key = f"{scenario}_{'loop' if repair else 'direct'}_{extra_servers+2}"
        samples = {mode:[] for mode in MODES}
        for i in range(repetitions+1):
            modes = MODES[i%len(MODES):]+MODES[:i%len(MODES)]
            for mode in modes:
                started = perf_counter()
                evidence = run(db,scenario,mode,repair=repair,extra_servers=extra_servers)
                if evidence["outcome"]["status"] in ("DB_ERROR","FAILED"):
                    raise RuntimeError(evidence["outcome"])
                if i:
                    samples[mode].append(sample(evidence,(perf_counter()-started)*1000))
        cases[key] = {mode:dict(samples=rows,summary=summarize(rows)) for mode,rows in samples.items()}
        print(f"completed {key}",flush=True)
    return dict(postgres=db.execute("SELECT version()").fetchone()[0],platform=platform.platform(),
                repetitions=repetitions,warmup=1,method="Independent matched order per trial with rotating mode order",
                cases=cases)


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = run_suite(db,args.repetitions)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result)+"\n")
