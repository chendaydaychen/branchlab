"""Replay a training task through a PostgreSQL projection and the AppWorld evaluator."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from branchlab.exact_json import dumps
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Relation


class Follow:
    execution = "post_activation"
    read_events = ("artists",)
    description = {"workflow": "select the complete set meeting a popularity threshold"}

    def protect_commit(self, db, values):
        # A concurrent blind update can serialize after a snapshot decision.
        pass

    def __init__(self, schema, threshold, mutate):
        self.schema, self.threshold, self.mutate = schema, threshold, mutate
        self.relations = (Relation(schema, "artists"), Relation(schema, "decisions", True))
        self.semantic_workflow = self
        self.providers = (("C2", "svn", self.guards),)

    def guards(self, context):
        execution = context["execution"]
        source = next(q for q in execution["sql"] if q["event"] == "artists")
        target = execution["llm"][0]["node_id"]
        record = source["record"]
        rules = []
        for row in record["result_ref"]:
            binding = dict(name="n", source_sql_id=source["node_id"],
                           table_id=record["logical_dependencies"][0]["table_id"],
                           row_id={"id": row["id"]}, column_id="followers")
            op = "ge" if row["followers"] >= self.threshold else "lt"
            rules.append(dict(rule_id=f"artist{row['id']}", protected_result=target, bindings=[binding],
                              predicate=dict(op=op, args=[{"ref": "n"},
                                            {"const": dict(type="numeric", value=str(self.threshold))}])))
        return dumps(dict(version=1, rules=rules))

    def provider(self, event, context):
        rows = context["inputs"][0]["value"]
        return {"selection": json.dumps(sorted(r["id"] for r in rows if r["followers"] >= self.threshold))}

    def execute(self, engine, hook):
        source = engine.read("artists", self.relations[0])
        if self.mutate:
            self.mutate()
            self.mutate = None
        choice = engine.invoke("choose", "apply follower threshold", inputs=[source])
        engine.insert("save", self.relations[1], {"id": 1},
                      bindings=[dict(node=choice, key="selection", column="selection")])


def sample(artists, limit, mode, change, delay, *, fast=False, phone=False):
    schema = "music_" + uuid4().hex
    with connections(True) as (db, writer, _):
        configure_graph_plans(db, "compact")
        db.execute(f"CREATE SCHEMA {schema}")
        db.execute(f"CREATE TABLE {schema}.artists(id int PRIMARY KEY, followers int NOT NULL)")
        db.execute(f"CREATE TABLE {schema}.decisions(id int PRIMARY KEY, selection text)")
        db.execute(f"CREATE TABLE {schema}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")
        with db.cursor() as cur:
            cur.executemany(f"INSERT INTO {schema}.artists VALUES(%s,%s)", artists)
        key = next(i for i, count in artists if count >= limit)

        if phone and change == "stable":
            key = next(i for i, count in artists if count < limit)
        value = dict(artists)[key] + (-1 if phone else 1) if change == "stable" else limit-1
        writer.execute("SET lock_timeout='30s'")

        def update():
            start = perf_counter()
            with writer.transaction():
                writer.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                writer.execute(f"UPDATE {schema}.artists SET followers=%s WHERE id=%s", (value, key))
            return (perf_counter()-start)*1000

        with ThreadPoolExecutor(1) as pool:
            updates = []

            def mutate():
                updates.append(pool.submit(update))
                if mode != "T-2PL":
                    updates[0].result()

            task = Follow(schema, limit, mutate)
            task.single_decision = fast
            job = run(db, None, task, mode, provider=task.provider, model_delay=delay, verify=False)
            writer_ms = updates[0].result()
        if job["outcome"] != "COMMITTED":
            raise RuntimeError((mode, job["outcome"], job["reason"]))
        expected = [r[0] for r in db.execute(f"SELECT id FROM {schema}.artists WHERE followers >= %s ORDER BY id",
                                            (limit,))]
        selected = json.loads(db.execute(f"SELECT selection FROM {schema}.decisions").fetchone()[0])
        before = sorted(i for i, count in artists if count >= limit)
        if (expected == before) != (change == "stable"):
            raise ValueError("unexpected perturbation")
        # SSI reads a serializable snapshot. 2PL blocks the blind writer.
        if selected != (before if mode in ("T-2PL", "T-SSI") else expected):
            raise ValueError("incorrect durable selection")
        return selected, dict(mode=mode, change=change, delay=delay, sql_pass=True,
                              current=selected == expected, writer_ms=writer_ms,
                              plan_ms=job["initial_plan_ms"], validation_ms=float(job["validation_ms"] or 0),
                              other_ms=job["logical_total_ms"]-job["model_ms"], fast=fast,
                              calls=job["model_calls"], repairs=job["local_repairs"],
                              restarts=job["whole_restarts"], ms=job["logical_total_ms"])


def main():
    from appworld import AppWorld, load_task_ids

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    args = parser.parse_args()
    task_id = "07b42fd_1"
    if task_id not in load_task_ids("train"):
        raise ValueError("expected training split")
    with args.out.open("x") as out:
        for mode in ("T-Repair", "BL-Semantic"):
            with AppWorld(task_id=task_id) as world:
                instruction = world.task.instruction
                genre = re.search(r"all the (\w+) artists", instruction).group(1)
                limit = int(re.search(r"at least (\d+)", instruction).group(1))
                artists = []
                page = 0
                while True:
                    items = world.apis.spotify.search_artists(genre=genre, page_index=page, page_limit=20)
                    artists.extend((r["artist_id"], r["follower_count"]) for r in items)
                    if len(items) < 20:
                        break
                    page += 1
                for change in ("crossing", "stable"):
                    # AppWorld freezes the interpreter clock. Keep all SQL
                    # timing and deadline checks in an unfrozen child process.
                    result = subprocess.run(
                        [sys.executable, "-m", "benchmarks.task13.appworld_follow", "--sql-worker"],
                        input=json.dumps([artists, limit, mode, change, args.delay]),
                        capture_output=True, text=True, check=True)
                    ids, report = json.loads(result.stdout)
                    if report["ms"] < report["calls"] * args.delay:
                        raise ValueError("invalid elapsed time")
                    report.update(task=task_id, official_pass=None)
                    # The official state is fixed. Only submit the branch whose
                    # update preserves its target set to the external evaluator.
                    if change == "stable":
                        world.execute(f"""
sup = apis.supervisor
music = apis.spotify
credential = next(x['password'] for x in sup.show_account_passwords() if x['account_name']=='spotify')
session = music.login(username=sup.show_profile()['email'], password=credential)
for artist in {ids!r}:
    music.follow_artist(artist_id=artist, access_token=session['access_token'])
sup.complete_task()
""")
                        report["official_pass"] = world.evaluate().success
                        if not report["official_pass"]:
                            raise ValueError("AppWorld state check failed")
                    print(json.dumps(report), file=out, flush=True)
                    print(report, flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--sql-worker"]:
        print(json.dumps(sample(*json.load(sys.stdin))))
    else:
        main()
