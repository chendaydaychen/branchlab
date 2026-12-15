"""Replay the booking action of two fixed itineraries with concurrent seat changes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import runpy
from time import monotonic, sleep
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

from .tau_retail import REVISION, Relation, configure_graph_plans, connections, dumps, load_source, run


def source(repo):
    load_source(repo)  # checks the pinned revision and tracked source files
    root = repo / "tau_bench/envs/airline"
    tasks = runpy.run_path(str(root / "tasks.py"))["tasks"]
    data = {k: json.loads((root / "data" / (k + ".json")).read_text())
            for k in ("users", "reservations", "flights")}
    base = ModuleType("tau_bench.envs.tool")
    base.Tool = runpy.run_path(str(root.parent / "tool.py"))["Tool"]
    with patch.dict("sys.modules", {"tau_bench.envs.tool": base}):
        book = runpy.run_path(str(root / "tools/book_reservation.py"))["BookReservation"].invoke
    return tasks, data, book


class Booking:
    execution = "post_activation"
    description = {"workflow": "confirm fixed itinerary if all legs have enough seats"}

    def __init__(self, args, data, book, *, scoped=True):
        self.scoped = scoped
        self.schema = "air_" + uuid4().hex
        self.relations = (Relation(self.schema, "legs"), Relation(self.schema, "decisions", True))
        self.args, self.data, self.book = args, data, book
        self.count = len(args["passengers"])
        self.seats = [data["flights"][f["flight_number"]]["dates"][f["date"]]["available_seats"][args["cabin"]]
                      for f in args["flights"]]
        self.read_events = tuple(f"read{i}" for i in range(len(self.seats)))
        self.pure_events = tuple(f"leg{i}" for i in range(len(self.seats)))
        self.semantic_workflow = self
        self.providers = (("C1", "pruning", self.prune), ("C2", "svn", self.guards))
        self.after_read = None
        self.confirmations = []

    def oracle(self, seats):
        fixture = deepcopy(self.data)
        for leg, n in zip(self.args["flights"], seats):
            date = fixture["flights"][leg["flight_number"]]["dates"][leg["date"]]
            date["available_seats"][self.args["cabin"]] = n
        result = self.book(fixture, **deepcopy(self.args))
        if result.startswith("Error: not enough seats"):
            return "REJECTED"
        return json.dumps(json.loads(result), sort_keys=True)

    def itinerary(self):
        # All non-capacity fields are immutable in this single-booking fixture.
        args = deepcopy(self.args)
        for leg in args["flights"]:
            flight = self.data["flights"][leg["flight_number"]]
            price = flight["dates"][leg["date"]]["prices"][args["cabin"]]
            leg.update(origin=flight["origin"], destination=flight["destination"], price=price)
        args["payment_history"] = args.pop("payment_methods")
        args.update(reservation_id="HATHAT", created_at="2024-05-15T15:00:00")
        return json.dumps(args, sort_keys=True)

    def prune(self, execution):
        reads = {n["event"]: n for n in execution["sql"]}
        models = {n["event"]: n for n in execution["llm"]}
        rules = []
        for read, event in zip(self.read_events, self.pure_events):
            node = reads[read]
            rule = dict(source_sql_id=node["node_id"], target_llm_id=models[event]["node_id"],
                        table_id=node["record"]["logical_dependencies"][0]["table_id"],
                        remove_columns=["label"])
            if self.scoped:
                # The physical scan also records nonmatching legs. Each consumer
                # depends only on the unique id selected by its equality filter.
                row, = node["record"]["result_ref"]
                rule["remove_rows"] = dict(mode="except", row_ids=[{"id": row["id"]}])
            rules.append(rule)
        return dumps(dict(version=1, rules=rules))

    def guards(self, context):
        execution = context["execution"]
        reads = {n["event"]: n for n in execution["sql"]}
        models = {n["event"]: n for n in execution["llm"]}
        rules = []
        for read, event in zip(self.read_events, self.pure_events):
            node = reads[read]
            row, = node["record"]["result_ref"]
            binding = dict(name="qty", source_sql_id=node["node_id"],
                           table_id=node["record"]["logical_dependencies"][0]["table_id"],
                           row_id={"id": row["id"]}, column_id="seats")
            predicate = dict(op="gt" if row["seats"] >= self.count else "le",
                             args=[{"ref": "qty"}, {"const": {"type": "numeric", "value": str(self.count-1)}}])
            rules.append(dict(rule_id=event, protected_result=models[event]["node_id"],
                              bindings=[binding], predicate=predicate))
        return dumps(dict(version=1, rules=rules))

    def provider(self, event, context):
        inputs = [i["value"] for i in context["inputs"]]
        if event in self.pure_events:
            return {"eligible": inputs[0][0]["seats"] >= self.count}
        result = self.initial if all(x["eligible"] for x in inputs) else "REJECTED"
        self.confirmations.append(result)
        return {"result": result}

    def execute(self, engine, hook):
        catalog, destination = self.relations
        reads = [engine.read(name, catalog, filter={"id": i}) for i, name in enumerate(self.read_events)]
        if self.after_read:
            notify, self.after_read = self.after_read, None
            notify()
        legs = [engine.invoke(event, "check capacity", inputs=[read])
                for event, read in zip(self.pure_events, reads)]
        proposal = engine.invoke("proposal", "confirm itinerary", inputs=legs)
        engine.insert("submit", destination, {"id": 1},
                      bindings=[dict(node=proposal, key="result", column="result")])

    def protect_commit(self, db, values):
        db.execute(f"SELECT id FROM {self.schema}.legs FOR SHARE").fetchall()


def sample(db, writer, spec, mode, change, delay, *, leg_index=0):
    schema = spec.schema
    spec.initial = spec.itinerary()
    if spec.initial != spec.oracle(spec.seats) or spec.seats[leg_index] <= spec.count:
        raise ValueError("invalid initial capacity")
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.legs(id int PRIMARY KEY,label text,seats int)")
    db.execute(f"CREATE TABLE {schema}.decisions(id int PRIMARY KEY,result text)")
    db.execute(f"CREATE TABLE {schema}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")
    for i, n in enumerate(spec.seats):
        db.execute(f"INSERT INTO {schema}.legs VALUES(%s,%s,%s)", (i, spec.args["flights"][i]["flight_number"], n))
    configure_graph_plans(db, "compact")
    if mode == "T-SSI":
        writer.execute("SET default_transaction_isolation='serializable'")
    updated = spec.seats[leg_index]-1 if change == "enough" else spec.count-1

    def mutate():
        start = monotonic()
        xid, = writer.execute(f"UPDATE {schema}.legs SET seats=%s WHERE id=%s RETURNING xmin",
                              (updated, leg_index)).fetchone()
        return xid, (monotonic()-start)*1000

    future = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        def notify():
            nonlocal future
            future = pool.submit(mutate)
            if mode != "T-2PL":
                future.result()
                return
            limit = monotonic()+5
            while not db.execute("SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))",
                                 (writer.info.backend_pid,)).fetchone()[0]:
                if future.done() or monotonic() >= limit:
                    raise RuntimeError("expected blocked writer")
                sleep(.005)

        spec.after_read = notify if change != "none" else None
        result = run(db, None, spec, mode, model_delay=delay, provider=spec.provider, deadline_s=60,
                     verify=False, diagnose=True)
        xid, elapsed = future.result() if future else (None, None)
    if result["outcome"] != "COMMITTED":
        raise RuntimeError((mode, result["outcome"], result["reason"]))
    (stored, at), = db.execute(f"SELECT result,pg_xact_commit_timestamp(xmin) FROM {schema}.decisions").fetchall()
    before = False
    if xid:
        changed, = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()
        before = changed < at
        if changed == at or before != (mode != "T-2PL"):
            raise ValueError("unexpected writer order")
    final_seats = list(spec.seats)
    if before:
        final_seats[leg_index] = updated
    expected = spec.oracle(final_seats)
    if stored != expected or stored != spec.confirmations[-1]:
        raise ValueError("booking decision does not match upstream or confirmation")
    return dict(result, writer_ms=elapsed, writer_first=before, change=change, revision=REVISION,
                oracle_pass=True, accepted=stored != "REJECTED", legs=len(spec.seats), scoped=spec.scoped,
                changed_leg=leg_index if xid else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--unscoped", action="store_true", help="Reproduce 14R column-only pruning")
    args = parser.parse_args()
    tasks, data, book = source(args.upstream)
    modes = ["T-OCC", "T-2PL", "T-SSI", "T-Cache", "BL-Semantic"]
    with args.out.open("x") as out:
        for change in ("none", "enough", "shortage"):
            for offset, index in enumerate((0, 32)):
                action, = [a for a in tasks[index]["actions"] if a["name"] == "book_reservation"]
                for mode in modes[offset:] + modes[:offset]:
                    with connections(True) as (db, writer, _):
                        spec = Booking(action["arguments"], data, book, scoped=not args.unscoped)
                        job = sample(db, writer, spec, mode, change, args.delay)
                    out.write(dumps(dict(job, task_index=index, strategy=mode))+"\n")
                    out.flush()
                    print(index, change, mode, job["model_calls"], job["accepted"], flush=True)


if __name__ == "__main__":
    main()
