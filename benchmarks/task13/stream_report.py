"""Validate matched batches, summarize costs and bootstrap paired batch ratios."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from math import ceil
from pathlib import Path
from random import Random
from statistics import median

from .concurrent_agents import STRATEGIES
from .stream import CATALOG_PATHS, GRAPH_PATHS, INITIAL_PATHS, LAZY_PATHS, PAPER_PATHS, PARALLEL_PATHS, PATHS, RECOVERY_PATHS, TEMPLATE_PATHS, TIMING_PATHS


def ratio_interval(ratios):
    result = {"median": median(ratios), "pairs": len(ratios)}
    if len(ratios) >= 10:
        rng = Random(1401)
        draws = sorted(median(rng.choices(ratios, k=len(ratios))) for _ in range(10000))
        result["bootstrap95"] = [draws[249], draws[9749]]
    return result


def exposed(job, writers):
    # Conservative lower bound: writer statement entirely between two reads.
    windows = job["trace"][0].get("input_windows", [])
    return len(windows) >= 2 and any(
        windows[0][1] < w["start_ns"] <= w["end_ns"] < windows[-1][0] for w in writers)


def summary(batches):
    jobs = [j for b in batches for j in b["rows"]]
    writers = [w for b in batches for w in b["writer"]]
    committed = [w for w in writers if w["status"] == "COMMITTED"]
    latencies = sorted((w["end_ns"]-w["arrival_ns"])/1e6 for w in committed)
    on_time = sum(b["on_time"] for b in batches)
    rounds = [r for j in jobs for t in j["trace"] for r in t.get("rounds", [])]
    api = defaultdict(float)
    for r in rounds:
        for a in r["api"]:
            api[a["operation"]] += a["ms"]
    totals = {name: sum(j[name] or 0 for j in jobs) for name in (
        "model_calls", "plan_calls", "whole_restarts", "local_repairs", "read_refusals")}
    totals["template_hits"] = sum(len(t.get("template_hits", ())) for j in jobs for t in j["trace"])
    totals["observations"] = len(rounds)
    totals["final_attempts"] = sum(j["final_attempts"] or 0 for j in jobs)
    costs = {name: median(j[name] or 0 for j in jobs) for name in (
        "arrival_to_ack_ms", "logical_total_ms", "model_ms", "plan_ms", "initial_plan_ms",
        "validation_ms", "lock_wait_ms")}
    costs["residual_ms"] = median(j["logical_total_ms"]-j["model_ms"]-j["plan_ms"] for j in jobs)
    initial = [j["trace"][0] for j in jobs]
    if all("initial_callback_ms" in t for t in initial):
        costs["initial_residual_ms"] = median(t["initial_execution_ms"] - t["initial_callback_ms"] for t in initial)
    for field in ("preflight_ms", "lock_and_catalog_ms"):
        costs[field] = median(sum((f.get("timings") or {}).get(field, 0)
                                  for t in j["trace"] for f in t.get("certificates", [])) for j in jobs)
    acknowledgements = sorted(j["arrival_to_ack_ms"] for j in jobs if j["acknowledged_by_deadline"])
    return dict(p95_ack_ms=acknowledgements[ceil(.95*len(acknowledgements))-1] if acknowledgements else None,
                batches=len(batches), jobs=len(jobs), on_time=on_time,
                goodput=median(b["goodput"] for b in batches),
                outcomes=Counter(j["outcome"] for j in jobs), totals=totals, median=costs,
                calls_per_on_time=totals["model_calls"]/on_time if on_time else None,
                writer_requests=len(writers), writer_commits=len(committed),
                writer_errors=Counter(w["sqlstate"] for w in writers if w["status"] != "COMMITTED"),
                writer_ack_ms=median(latencies) if latencies else None,
                writer_p95_ms=latencies[ceil(.95*len(latencies))-1] if len(latencies) >= 20 else None,
                confirmed_overlap=sum(exposed(j, [w for w in b["writer"] if w["status"] == "COMMITTED"])
                                      for b in batches for j in b["rows"]),
                api_ms_per_job={name: value/len(jobs) for name, value in api.items()},
                decisions=Counter(d for r in rounds for _, d in r["decisions"]),
                plan_reasons=Counter(f["reason"] for r in rounds for p in (r["plans"] or {}).get("phases", [])
                                     for f in p["families"].values()))


def template_costs(batches):
    sources = Counter()
    waits = []
    first_repairs = []
    initial_bindings = []
    seed_inclusive = []
    seed_calls = 0
    seed_ms = []
    for b in batches:
        seed = b["warmup"]
        if not seed or not seed["oracle_pass"]:
            raise ValueError("missing audited seed")
        seed_calls += seed["plan_calls"]
        seed_ms.append(seed["logical_total_ms"])
        first_repairs.append(b["rows"][0]["local_repairs"])
        span = max(j["end_ns"] for j in b["rows"]) - min(j["arrival_ns"] for j in b["rows"])
        seed_inclusive.append((span / 1e6 + seed["logical_total_ms"])/b["jobs"])
        for job in b["rows"]:
            for trace in job["trace"]:
                if "template_source" in trace:
                    sources[trace["template_source"]] += 1
                    waits.append(trace["template_wait_ms"])
                    if trace.get("status") == "DEADLINE" and "initial_plan" not in trace:
                        continue
                    initial_bindings.append(sum(f["callbacks_succeeded"] for phase in
                                               trace["initial_plan"]["plan_update_stats"]["phases"]
                                               for f in phase["families"].values()))
    return dict(sources=sources, seed_plan_calls=seed_calls, seed_ms=median(seed_ms),
                initial_family_bindings=sum(initial_bindings), first_job_repairs=sum(first_repairs),
                ms_per_job_charging_seed=median(seed_inclusive),
                wait_max_ms=max(waits, default=0), wait_total_ms=sum(waits),
                first_job_ack_ms=median(b["rows"][0]["arrival_to_ack_ms"] for b in batches))


def physical_costs(batches):
    traces = [t for b in batches for j in b["rows"] for t in j["trace"]]
    interrupted = Counter()
    for t in traces:
        status = t.get("physical_status")
        if t.get("status") == "DEADLINE" and not t.get("certificates"):
            interrupted[status or "before_strict_attempt"] += 1
            continue
        if not status or t["certificates"][0]["status"] != status:
            raise ValueError("missing strict certification trace")
        if status != "REFRESH_REQUIRED" and (len(t["certificates"]) != 1 or "initial_plan" in t
                                              or any(c["kind"] == "plan" for c in t["calls"])):
            raise ValueError("unexpected fallback after terminal decision")
    observed = [t for t in traces if t.get("physical_status")]
    return dict(status=Counter(t["physical_status"] for t in observed),
                interrupted_without_certificates=interrupted,
                seal_ms=median(t["seal_ms"] for t in observed) if observed else None,
                attempt_ms=median(t["physical_ms"] for t in observed) if observed else None)


def paper_comparisons(trials):
    """Charge one independently audited seed to each batch, including its model calls."""
    def charged(b):
        duration = max(j["end_ns"] for j in b["rows"]) - min(j["arrival_ns"] for j in b["rows"])
        return b["on_time"] / (duration / 1e9 + b["warmup"]["logical_total_ms"] / 1000)

    results = {}
    for pair in trials.values():
        for engine, batch in pair.items():
            if batch["warmup"]["plan_calls"] != (3 if engine == "prepared" else 0):
                raise ValueError("unexpected setup plan calls")
            if engine == "restart" and any(j["plan_calls"] or j["local_repairs"] for j in batch["rows"]):
                raise ValueError("restart control used semantic recovery")
            if engine == "prepared" and any(t.get("template_source") == "cold"
                                            for j in batch["rows"] for t in j["trace"]):
                raise ValueError("prepared template was lost")
    for numerator in ("compact", "prepared"):
        for denominator in PAPER_PATHS:
            if numerator == denominator or any(not pair[denominator]["on_time"] for pair in trials.values()):
                continue
            results[numerator + "_over_" + denominator] = {
                "goodput": ratio_interval([p[numerator]["goodput"] / p[denominator]["goodput"]
                                            for p in trials.values()]),
                "charging_seed": ratio_interval([charged(p[numerator]) / charged(p[denominator])
                                                 for p in trials.values()])}
    return results


def audit_choices(job, policy):
    """Check each retained output against the previous attempt and durable result."""
    previous = None
    decisions = Counter()
    for trace in job["trace"]:
        choices = trace.get("choice_decisions", [])
        prior = {d["event"]: d for d in previous.get("choice_decisions", [])} if previous else {}
        calls = {c["event"]: c for c in trace["calls"] if c["kind"] == "model" and c["ok"]}
        if len({d["event"] for d in choices}) != len(choices):
            raise ValueError("duplicate model decision")
        for choice in choices:
            event, decision = choice["event"], choice["decision"]
            decisions[decision] += 1
            if decision in ("guard", "exact"):
                old = prior.get(event)
                if (not old or previous.get("physical_status") != "REFRESH_REQUIRED"
                        or choice["source_graph"] != previous["graph"] or choice["source_graph"] == trace["graph"]
                        or choice["source_node"] != old["observed_node"]
                        or choice["selected_id"] != old["selected_id"] or event in calls
                        or old["model_ms"] <= old["check_ms"]):
                    raise ValueError("invalid reuse lineage")
                if decision == "guard" and (policy not in ("adaptive", "parallel") or choice["row_count"] != 1):
                    raise ValueError("unsupported semantic choice")
            elif decision in ("initial", "recompute", "cheap_restart"):
                if event not in calls or calls[event]["output"]["id"] != choice["selected_id"]:
                    raise ValueError("missing or mismatched model output")
            else:
                raise ValueError("unknown model decision")
        if trace["status"] == "COMMITTED":
            selected = {d["event"]: d["selected_id"] for d in choices}
            if selected != {f"m{i}": key for i, key in enumerate(job["actual"])}:
                raise ValueError("durable choice mismatch")
        previous = trace
    return decisions


def report(path, compare_paths=False, compare_catalog=False, compare_templates=False, compare_lazy=False,
           compare_graph=False, compare_initial=False, compare_timing=False, paper=False, recovery=False, parallel=False):
    strategies = CATALOG_PATHS if compare_catalog else PATHS if compare_paths else STRATEGIES
    if compare_templates:
        strategies = TEMPLATE_PATHS
    if compare_lazy:
        strategies = LAZY_PATHS
    if compare_graph:
        strategies = GRAPH_PATHS
    if compare_initial:
        strategies = INITIAL_PATHS
    if compare_timing:
        strategies = TIMING_PATHS
    if paper:
        strategies = PAPER_PATHS
    if recovery:
        strategies = RECOVERY_PATHS
    if parallel:
        strategies = PARALLEL_PATHS
    groups = defaultdict(lambda: defaultdict(dict))
    with path.open() as stream:
        for line in stream:
            b = json.loads(line)
            rows = b["rows"]
            passed = sum(j["acknowledged_by_deadline"] for j in rows)
            if len(rows) != b["jobs"] or passed != b["on_time"] or not all(j["oracle_pass"] for j in rows):
                raise ValueError("failed audit or missing jobs")
            pair = groups[b["cell"], b["kind"]][b["trial"]]
            if b["engine"] in pair:
                raise ValueError("duplicate batch")
            pair[b["engine"]] = b
    output = []
    for (cell, kind), trials in groups.items():
        signatures = set()
        for pair in trials.values():
            if set(pair) != set(strategies):
                raise ValueError("missing baseline")
            for b in pair.values():
                epoch = min(j["arrival_ns"] for j in b["rows"])
                schedule = tuple((w["arrival_ns"]-epoch) for w in b["writer"])
                if schedule != tuple(t*1000000 for t in b["offsets_ms"]):
                    raise ValueError("unexpected writer schedule")
                if any(w.get("branch", 0) != i % b.get("writer_count", 1) for i, w in enumerate(b["writer"])):
                    raise ValueError("unexpected writer branch")
                signatures.add((b.get("writer_count", 1), b["jobs"], b["concurrency"], b["arrival_interval_ms"], b["deadline_s"],
                                b["model_delay_ms"], b["plan_delay_ms"], b["extension"], schedule,
                                tuple(j["arrival_ns"]-epoch for j in b["rows"])))
        if len(signatures) != 1:
            raise ValueError("unmatched schedules")
        stats = {e: summary([p[e] for p in trials.values()]) for e in strategies}
        if compare_templates or compare_lazy or compare_graph or compare_initial or compare_timing or paper or recovery or parallel:
            for e in strategies:
                stats[e]["templates"] = template_costs([p[e] for p in trials.values()])
        if compare_lazy:
            stats["lazy"]["physical"] = physical_costs([p["lazy"] for p in trials.values()])
        if compare_graph or compare_initial or compare_timing or paper or recovery or parallel:
            for e in strategies:
                if e not in STRATEGIES:
                    stats[e]["physical"] = physical_costs([p[e] for p in trials.values()])
        if parallel:
            # Callback durations are summed even when two callbacks overlap.
            stats["parallel"]["median"].pop("residual_ms")
        if recovery or parallel:
            for e in strategies[1:] if parallel else ("exact", "adaptive"):
                decisions = Counter()
                for pair in trials.values():
                    for job in pair[e]["rows"]:
                        decisions.update(audit_choices(job, e))
                stats[e]["choice_decisions"] = decisions
        ratios = {}
        for engine in strategies[:-1]:
            if all(p[engine]["goodput"] for p in trials.values()):
                ratios[engine] = ratio_interval([p[strategies[-1]]["goodput"]/p[engine]["goodput"]
                                                 for p in trials.values()])
        group = dict(cell=cell, kind=kind, plan_delay_ms=pair[strategies[-1]]["plan_delay_ms"],
                     offsets_ms=pair[strategies[-1]]["offsets_ms"],
                     numerator=strategies[-1], stats=stats, semantic_goodput_ratio=ratios)
        if compare_templates and all(p["cached"]["goodput"] for p in trials.values()):
            group["cold_over_cached"] = ratio_interval([p["cold"]["goodput"]/p["cached"]["goodput"]
                                                         for p in trials.values()])
        if paper:
            group["paired"] = paper_comparisons(trials)
        output.append(group)
    if not output:
        raise ValueError("empty experiment")
    return dict(file=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), groups=output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    compare = parser.add_mutually_exclusive_group()
    compare.add_argument("--compare-paths", action="store_true")
    compare.add_argument("--compare-catalog", action="store_true")
    compare.add_argument("--compare-templates", action="store_true")
    compare.add_argument("--compare-lazy", action="store_true")
    compare.add_argument("--compare-graph", action="store_true")
    compare.add_argument("--compare-initial", action="store_true")
    compare.add_argument("--compare-timing", action="store_true")
    compare.add_argument("--paper", action="store_true")
    compare.add_argument("--compare-recovery", action="store_true")
    compare.add_argument("--compare-parallel", action="store_true")
    args = parser.parse_args()
    args.out.write_text(json.dumps([report(p, args.compare_paths, args.compare_catalog, args.compare_templates,
                                           args.compare_lazy, args.compare_graph,
                                           args.compare_initial, args.compare_timing, args.paper, args.compare_recovery, args.compare_parallel)
                                    for p in args.files], indent=2)+"\n")
