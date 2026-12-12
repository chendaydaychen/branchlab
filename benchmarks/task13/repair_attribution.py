"""Identify the table and key changes behind concurrent repair rounds."""
import argparse
from collections import Counter
import json
from pathlib import Path

from .report import distribution, manifest


def table_class(name):
    if name.startswith("dest"):
        return "result_table"
    if name.startswith("items"):
        return "input_table"
    return "other_or_unknown"


def evidence_for(final, names, job_id):
    cert = final.get("evidence") or {}
    changed = {}
    for sql in cert.get("per_sql", []):
        flags = {k: sql[k] for k in ("full_key_set_equal", "matched_keys_equal", "query_result_equal")}
        if not all(flags.values()):
            changed[sql["sql_id"]] = dict(table=names.get(str(sql["table_id"]), "?"), **flags, rows=[])
    for row in cert.get("external_row_evidence", []):
        if row["sql_id"] in changed and (row["old_token"] != row["new_token"] or not row["equal_value"]):
            changed[row["sql_id"]]["rows"].append(dict(
                key=row["row_id"], own=row["own"], event="insert" if row["old_token"] is None
                else "delete" if row["new_token"] is None else "version_or_value_change"))
    found = {table_class(s["table"]) for s in changed.values()}
    foreign_only = bool(changed) and all(
        table_class(s["table"]) == "result_table" and s["matched_keys_equal"] and s["query_result_equal"]
        and s["rows"] and all(not row["own"] and row["event"] == "insert"
                              and isinstance(row["key"].get("job_id"), int) and row["key"]["job_id"] != job_id
                              for row in s["rows"]) for s in changed.values())
    collisions = [w for w in cert.get("write_checks", []) if w.get("version_ref") is not None]
    category = ("target_key_collision" if collisions else "other_jobs_inserted" if foreign_only
                else "input_and_result" if {"input_table", "result_table"} <= found
                else "input_table" if "input_table" in found else "result_table" if "result_table" in found
                else "unknown")
    return dict(category=category, sql={str(key): value for key, value in changed.items()},
                semantic_reason=cert.get("semantic_reason"), collisions=collisions)


def describe_round(round_result, names):
    obs = (round_result.get("observation") or {}).get("report", {})
    validation = obs.get("validation_report", {})
    changes = []
    for check in validation.get("logical_checks", []):
        if check["status"] == "MEMBERSHIP_CHANGED":
            changes.append(dict(table=names.get(str(check["dependency"]["table_id"]), "?"),
                                sql=check["sql_id"], added=check["added_keys"], removed=check["removed_keys"]))
    phases = round_result["plans"]["phases"]
    return dict(operation=round_result["api"][0]["operation"] if round_result["api"] else None,
                status=round_result["status"], invalid_steps=[
                    dict(event=n["event"], reasons=n["direct_reasons"]) for n in obs.get("node_states", [])
                    if n["state"] == "INVALID"], membership_changes=changes,
                model=[c["event"] for c in round_result["model_calls"]],
                model_ms=sum(c["ms"] for c in round_result["model_calls"]),
                plan_ms=sum(c["ms"] for c in round_result["plan_calls"]),
                plan_reasons=[f["reason"] for p in phases for f in p["families"].values()],
                plan_prepare_ms=sum(p.get("prepare_ms", 0) for p in phases),
                plan_install_ms=sum(p.get("compile_install_ms", 0) for p in phases),
                rr_ms=round_result["rr_ms"])


def analyze(paths):
    groups, failures = [], []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            cohort = json.loads(line)
            if not all(j["oracle_pass"] for j in cohort["rows"]):
                raise ValueError(f"invalid durable result in {path}")
            mode = dict(engine=cohort["engine"], conflict=cohort["conflict"], workers=cohort["concurrency"],
                        isolated=cohort["separate_results"], trial=cohort["trial"])
            names = cohort["relation_names"]
            causes, plan_reasons = Counter(), Counter()
            failed, rounds_ms = Counter(), []
            for job in cohort["rows"]:
                finals, rounds = [], []
                for attempt in job["trace"]:
                    finals.extend(evidence_for(f, names, job["job_id"]) for f in attempt.get("certificates", [])
                                  if f["status"] in ("REFRESH_REQUIRED", "WRITE_BLOCKED", "UNVERIFIABLE"))
                    rounds.extend(describe_round(r, names) for r in attempt.get("rounds", []))
                causes.update(f["category"] for f in finals)
                plan_reasons.update(reason for r in rounds for reason in r["plan_reasons"])
                rounds_ms.extend(r["rr_ms"] for r in rounds if r["status"] == "REPAIR_STARTED")
                if job["outcome"] != "COMMITTED":
                    failed.update(f["category"] for f in finals)
                    failures.append(dict(**mode, job_id=job["job_id"], logical_id=job["logical_id"],
                        status=job["outcome"], reason=job["reason"], final_refusals=finals, rounds=rounds,
                        model_calls=job["model_calls"], plan_calls=job["plan_calls"],
                        initial_plan_ms=job["initial_plan_ms"], validation_ms=job["validation_ms"],
                        logical_total_ms=job["logical_total_ms"]))
            groups.append(dict(**mode, outcomes=cohort["outcomes"], on_time=cohort["on_time"],
                throughput=cohort["committed_per_s"], refusal_categories=causes, failed_job_refusals=failed,
                plan_reasons=plan_reasons, repair_rr_ms=distribution(rounds_ms),
                initial_plan_ms=distribution(j["initial_plan_ms"] for j in cohort["rows"]),
                validation_ms=distribution(j["validation_ms"] for j in cohort["rows"]),
                attempted_model_calls=sum(j["model_calls"] for j in cohort["rows"]),
                attempted_plan_calls=sum(j["plan_calls"] for j in cohort["rows"]),
                completed_repairs=sum(j["local_repairs"] for j in cohort["rows"])))
    return dict(raw=[manifest(path) for path in paths], cohorts=groups, failures=failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(analyze(args.raw), separators=(",", ":"), ensure_ascii=False)+"\n",
                        encoding="utf-8")
