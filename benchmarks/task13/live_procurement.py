"""Use an OpenAI-compatible decision provider with deterministic procurement guards."""
import argparse
import getpass
import json
import os
import subprocess
import tempfile
from pathlib import Path
import urllib.error
import urllib.request

from branchlab.exact_json import dumps
from .mechanism_benchmark import Procurement, ProcurementWorkflow, UNIFIED_CASES
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Stop, choose, setup
from .procurement_rules import GeneratedRules, INSTRUCTIONS


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Provider:
    rules = None
    def __init__(self, base, key, model, api):
        self.base, self.key, self.model, self.api = base.rstrip("/"), key, model, api
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

    def request(self, path, body=None):
        req = urllib.request.Request(self.base + "/" + path, dumps(body).encode() if body else None,
                                     {"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise Stop("MODEL_FAILED", f"HTTP {error.code}") from None
        except (OSError, ValueError):
            raise Stop("MODEL_FAILED", "network or JSON error") from None

    def codex(self, prompt):
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "config.toml"
            config.write_text('model_provider = "lab"\n[model_providers.lab]\nname = "lab"\n'
                              f'base_url = {json.dumps(self.base)}\nwire_api = "responses"\n'
                              'env_key = "SEMCC_MODEL_KEY"\nrequest_max_retries = 0\nstream_max_retries = 0\n')
            env = dict(PATH=os.environ["PATH"], HOME=work, CODEX_HOME=work,
                       SEMCC_MODEL_KEY=self.key, NO_PROXY="*", LANG="C.UTF-8")
            try:
                result = subprocess.run(["codex", "exec", "--ephemeral", "--skip-git-repo-check",
                                         "--sandbox", "read-only", "--model", self.model,
                                         "-c", "features.shell_tool=false", "-o", "answer.txt", "-"],
                                        env=env, cwd=work, input=prompt, text=True,
                                        capture_output=True, timeout=90)
                if result.returncode:
                    import re
                    status = re.search(r"\b(401|403|404|429|5\d\d)\b", result.stderr)
                    raise Stop("MODEL_FAILED", "Codex error " + (status[0] if status else str(result.returncode)))
                return (Path(work) / "answer.txt").read_text()
            except (OSError, subprocess.TimeoutExpired):
                raise Stop("MODEL_FAILED", "Codex unavailable or timed out") from None

    def __call__(self, event, context):
        prompt = {
            "L1": 'Select the first server in input order with price <= 10000 and memory >= 64. '
                  'Return only JSON {"server":"<id>"}.',
            "L2": 'Inputs are servers, selected server ID, and carriers. Find the selected server weight. '
                  'Pick the first carrier in input order with max_weight >= that weight. '
                  'Return only JSON {"logistics":"<id>"}.',
        }[event]
        if self.rules is not None:
            prompt = prompt.replace("Return only JSON", "Decision field example") + INSTRUCTIONS
        prompt += "\n" + dumps([x["value"] for x in context["inputs"]])
        try:
            if self.api == "codex":
                text = self.codex(prompt)
            elif self.api == "responses":
                result = self.request("responses", dict(model=self.model, input=prompt))
                text = next(c["text"] for item in result["output"] for c in item.get("content", [])
                            if c["type"] == "output_text")
            else:
                result = self.request("chat/completions", dict(model=self.model,
                                      messages=[dict(role="user", content=prompt)]))
                text = result["choices"][0]["message"]["content"]
            answer = json.loads(text)
        except (KeyError, IndexError, TypeError, ValueError, StopIteration):
            raise Stop("MODEL_FAILED", "invalid decision format") from None
        # Reject incorrect decisions. Never substitute the simulated answer.
        if self.rules is not None and isinstance(answer, dict):
            answer = self.rules.record(event, answer)
        if answer != choose(event, context):
            raise Stop("MODEL_FAILED", "decision failed deterministic check")
        return answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api", choices=("codex", "chat", "responses"), default="codex")
    parser.add_argument("--catalog", action="store_true")
    parser.add_argument("--generate-rules", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--cases", nargs="+", choices=[c[0] for c in UNIFIED_CASES],
                        default=["unchanged", "budget", "overweight", "carrier-valid"])
    args = parser.parse_args()
    if not args.catalog and not args.out:
        parser.error("--out is required for purchases")
    key = os.environ.get("SEMCC_MODEL_KEY") or getpass.getpass("Model key: ")
    provider = Provider(args.base, key, args.model, args.api)
    if args.catalog:
        ids = {x["id"] for x in provider.request("models")["data"]}
        print("listed", args.model in ids)
        return
    with args.out.open("x") as out:
        for case, scenario, weight in UNIFIED_CASES:
            if case not in args.cases:
                continue
            with connections(True) as (db, writer, _):
                provider.rules = GeneratedRules() if args.generate_rules else None
                task = Procurement(setup(db, 2).schema, semantic_workflow=provider.rules or ProcurementWorkflow())
                db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
                configure_graph_plans(db, "cached")
                job = run(db, writer, task, "BL-Semantic", scenario, provider=provider,
                          model_delay=0, plan_delay=0, deadline_s=300)
                order = db.execute(f"SELECT server_id,logistics_id FROM {task.schema}.orders").fetchall()
                calls = [(c["event"], round(c["ms"], 2), c["ok"])
                         for t in job["trace"] for c in t["calls"] if c["kind"] == "model"]
                result = dict(case=case, model=args.model, api=args.api, rules="deterministic", order=order,
                              calls=calls, **{k: job[k] for k in ("outcome", "oracle_pass", "model_calls",
                              "local_repairs", "whole_restarts", "logical_total_ms", "writer_outcome")})
                if provider.rules:
                    result.update(rules="generated", evidence=provider.rules.history,
                                  plans=[{k: len(t["initial_plan"][k]["rules"]) for k in ("pruning", "svn")}
                                         for t in job["trace"] if "initial_plan" in t])
                print(dumps(result), file=out, flush=True)
                print(dumps(result), flush=True)
                if job["outcome"] != "COMMITTED" or not job["oracle_pass"]:
                    raise SystemExit(job["reason"] or "audit failed")


if __name__ == "__main__":
    main()
