"""Audit and compact the immutable JSONL output from incremental_semantic_plans."""
from collections import defaultdict, Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

from benchmarks.incremental_semantic_plans import stats


def manifest(path):
    data = path.read_bytes()
    return dict(path=str(path), bytes=len(data), sha256=sha256(data).hexdigest())


def compact(result):
    rounds = result.get("rounds", [])
    phases = [p for r in rounds for p in r["stats"]["phases"]]
    families = [f for p in phases for f in p["families"].values()]
    api = [a for r in rounds for a in r["api"]] or result.get("api_calls", [])
    initial = result.get("initial", {}).get("plan_update_stats", {}).get("phases", [])
    legacy = "initial" not in result
    def total(key, source):
        return round(sum(x.get(key, 0) for x in source), 4)

    activation = total("ms", [a for a in api if a["operation"] == "activate_candidate"])
    plan_ms = total("ms", [a for a in api if "candidate" in a["operation"]])
    if not legacy:
        plan_ms += total("ms", [c for r in rounds for c in r["calls"]])
    return dict(status=result["status"], failure=result.get("failure"), published=result.get("published"),
                updated=result.get("updated"), lifecycle_ms=round(result.get("lifecycle_ms", 0), 4),
                setup_ms=round(result.get("setup_ms", 0), 4), freeze_ms=round(result.get("freeze_ms", 0), 4),
                plan_calls=result.get("plan_calls"), model_calls=result.get("model_calls"),
                rr_ms=result.get("rr_through_finish_ms") if legacy else [r["rr_ms"] for r in rounds],
                decisions=[f["decision"] for f in families], reasons=[f["reason"] for f in families],
                kept=sum(len(f["kept"]) for f in families), needed=sum(len(f["needed"]) for f in families),
                input_bytes=total("input_bytes", families), output_bytes=total("output_bytes", families),
                initial_input_bytes=sum(f["input_bytes"] for p in initial for f in p["families"].values()),
                plan_ms=round(plan_ms, 4) if not legacy else None, activation_ms=activation,
                map_ms=total("map_ms", phases), compare_ms=total("compare_ms", phases),
                view_ms=total("view_ms", phases), compile_ms=total("compile_install_ms", phases),
                request_bytes=total("request_bytes", phases), record_bytes=[p["record_bytes"] for p in phases if "record_bytes" in p],
                final=result.get("final", result.get("final_timings")), commit_ms=result.get("physical_commit_ms"))


def summarize(root):
    source = root / "12c3c-matrix.jsonl"
    baseline = root / "12c3c-baseline118.json"
    report = dict(matrix=manifest(source), baseline=manifest(baseline), environment="BranchLab_12C3C_Profile.json",
                  code="3588caa0955a061144f161a90f88700bfb038edc", baseline_code="7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b",
                  capacity=[], cases={}, baseline_cases={}, counts=Counter())
    for rows in (5000, 10000):
        p = root / f"12c3c-capacity-{rows}.json"
        report["capacity"].append(dict(manifest(p), rows=rows, **json.loads(p.read_bytes())))
    for k, c in json.loads(baseline.read_bytes())["cases"].items():
        report["baseline_cases"][k] = {m: [dict(index=s["index"], warmup=s["warmup"], status=s["status"],
            lifecycle_ms=s["lifecycle_ms"], freeze_ms=s["freeze_adopt_ms"], published=s["published"],
            plan_calls=s["plan_calls"], model_calls=s["model_calls"]) for s in v["samples"]]
            for m, v in c["strategies"].items()}
    for line in source.read_text().splitlines():
        x = json.loads(line)
        name = x["name"]
        case = report["cases"].setdefault(name, dict(params=x["params"], catalog=x["catalog"], samples=[]))
        item = compact(x["result"])
        if not x["warmup"]:
            report["counts"][item["status"]] += 1
        case["samples"].append(dict({k: x[k] for k in ("mode", "seed", "index", "warmup", "before", "after", "sequence")}, **item))
    fields = ("lifecycle_ms", "plan_calls", "model_calls", "freeze_ms", "plan_ms", "input_bytes", "output_bytes",
              "compile_ms", "activation_ms", "view_ms", "compare_ms", "map_ms")
    for name, case in report["cases"].items():
        by_mode = defaultdict(dict)
        for s in case["samples"]:
            assert s["status"] == {"collision":"WRITE_BLOCKED", "failure":"FAILED"}.get(name, "COMMITTED"), (name, s["failure"])
            if s["warmup"]:
                continue
            by_mode[s["mode"]][s["index"]] = s
        a, b = by_mode["full"], by_mode["validated"]
        assert len(a) == len(b) == 10
        for index, x in a.items():
            for field in ("published", "model_calls", "updated", "status"):
                assert x[field] == b[index][field], (name, index, field)
            if name.startswith("orders"):
                assert x["published"] == by_mode["legacy"][index]["published"] == [[1001, "B", "X"]]
            if name.startswith("delay") or name.startswith("hit") or name in ("changed-0", "single", "semantic", "exact"):
                assert (x["plan_calls"], b[index]["plan_calls"]) == (3, 0)
            if name == "families":
                assert (x["plan_calls"], b[index]["plan_calls"]) == (3, 1)
            if name == "no_repair":
                assert x["plan_calls"] == b[index]["plan_calls"] == 0
        if name in ("collision", "failure"):
            continue
        case["summary"] = {mode: {k: stats([s[k] for s in samples.values()]) for k in fields if samples[1][k] is not None}
                           for mode, samples in by_mode.items()}
        case["paired"] = {k: dict(ms_or_units=stats([b[i][k]-s[k] for i, s in a.items()]),
                                  percent=stats([100*(b[i][k]/s[k]-1) for i, s in a.items()]) if all(s[k] for s in a.values()) else None)
                          for k in fields}
        print(name, *[(m, round(v["lifecycle_ms"]["median"]), v["plan_calls"]["median"]) for m,v in case["summary"].items()])
    print(report["counts"])
    return report


if __name__ == "__main__":
    report = summarize(Path(sys.argv[1]))
    Path("docs/BranchLab_12C3C_Benchmark.json").write_text(
        json.dumps(report, ensure_ascii=False, separators=(",", ":")).replace('{"mode":', '\n{"mode":')+"\n")

